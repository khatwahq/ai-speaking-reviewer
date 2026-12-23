import json
import uuid

import httpx
import pytest

from speaking_reviewer import jobs, locales
from speaking_reviewer.feedback import FeedbackInput, WordError
from speaking_reviewer.feedback.deepseek import SYSTEM_PROMPT, DeepSeekFeedbackClient, build_user_message
from speaking_reviewer.models import Assessment
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers.stub import FakeProvider
from speaking_reviewer.storage import get_storage
from tests.test_pipeline import SPEECH, FakeFeedback, azure


def submit(client, tenant, attempt="att-1", **data):
    base = {"student_ref": "stu-1", "attempt_id": attempt, "reference_text": "Bonjour tout le monde", **data}
    files = {"audio": ("a.wav", SPEECH, "audio/wav")}
    return client.post("/v1/assessments", data=base, files=files, headers=tenant["headers"])


def test_allowlist_is_azures_pronunciation_assessment_list():
    assert len(locales.LOCALES) == 33
    assert {"en-US", "en-GB", "fr-FR", "de-DE", "es-ES"} <= set(locales.LOCALES)
    assert list(locales.LOCALES)[:5] == ["en-US", "en-GB", "fr-FR", "de-DE", "es-ES"]  # the academy's languages first
    assert locales.DEFAULT_LOCALE in locales.LOCALES
    assert all(loc.code == code and loc.language and loc.label for code, loc in locales.LOCALES.items())


def test_canonical_is_case_insensitive_and_strict():
    assert locales.canonical("fr-fr") == "fr-FR" and locales.canonical(" EN_gb ") == "en-GB"
    assert locales.canonical("xx-XX") is None and locales.canonical("xx") is None and locales.canonical("") is None


def test_locales_endpoint_lists_the_allowlist(client, tenant):
    r = client.get("/v1/locales", headers=tenant["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["default"] == "en-US" and len(body["locales"]) == 33
    assert body["locales"][2] == {"locale": "fr-FR", "language": "French", "label": "French (France)"}
    assert client.get("/v1/locales").status_code == 401


def test_default_is_en_us_and_is_returned(client, tenant, db):
    body = submit(client, tenant).json()
    assert body["locale"] == "en-US"
    assert db.get(Assessment, uuid.UUID(body["id"])).language == "en-US"


def test_supported_locale_is_stored_canonicalised_and_returned(client, tenant, db):
    r = submit(client, tenant, locale="fr-fr")
    assert r.status_code == 202 and r.json()["locale"] == "fr-FR"
    assert client.get(f"/v1/assessments/{r.json()['id']}", headers=tenant["headers"]).json()["locale"] == "fr-FR"


@pytest.mark.parametrize("bad", ["xx-XX", "xx", "klingon", "en-US; DROP", "fr-FR " + "x" * 40])
def test_unsupported_locale_is_422_and_holds_no_quota(client, tenant, db, bad):
    r = submit(client, tenant, locale=bad)
    assert r.status_code == 422
    assert db.query(Assessment).count() == 0
    if len(bad) < 32:
        assert r.json()["detail"] == "unsupported_locale"


def test_old_language_field_still_works_and_must_agree(client, tenant):
    assert submit(client, tenant, "a", language="de-DE").json()["locale"] == "de-DE"
    assert submit(client, tenant, "b", locale="de-DE", language="de-de").status_code == 202
    clash = submit(client, tenant, "c", locale="de-DE", language="fr-FR")
    assert clash.status_code == 422 and clash.json()["detail"].startswith("unsupported_locale")
    assert submit(client, tenant, "d", language="xx-XX").status_code == 422


def test_locale_reaches_azure_as_the_recognition_language(client, tenant, db):
    seen = []

    def handler(request):
        seen.append(request.url.params["language"])
        return azure()._transport.handler(request)

    submit(client, tenant, locale="es-ES")
    assert jobs.run_once(db, AssessmentPipeline(azure(handler), get_storage(), FakeFeedback()))
    assert seen == ["es-ES"]


def test_default_locale_reaches_azure_as_en_us(client, tenant, db):
    seen = []

    def handler(request):
        seen.append(request.url.params["language"])
        return azure()._transport.handler(request)

    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(azure(handler), get_storage(), FakeFeedback()))
    assert seen == ["en-US"]


def test_locale_is_in_the_finished_result_and_the_feedback_knows_the_language(client, tenant, db):
    job_id = submit(client, tenant, locale="fr-FR").json()["id"]
    provider, feedback = FakeProvider(), FakeFeedback()
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), feedback))
    body = client.get(f"/v1/assessments/{job_id}", headers=tenant["headers"]).json()
    assert body["status"] == "done" and body["locale"] == "fr-FR"
    assert provider.calls[0][2] == "fr-FR"
    assert feedback.seen[0].target_language == "French"


def test_billing_is_the_same_whatever_the_locale(client, tenant, db):
    ids = [submit(client, tenant, f"a{i}", locale=loc).json()["id"] for i, loc in enumerate(["en-US", "fr-FR"])]
    for _ in ids:
        jobs.run_once(db, AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback()))
    billed = {client.get(f"/v1/assessments/{i}", headers=tenant["headers"]).json()["billed_seconds"] for i in ids}
    assert len(billed) == 1


def test_deepseek_gets_the_language_and_the_prompt_stays_constant():
    data = FeedbackInput(70, 60, 80, "private words", "Bonjour.", [WordError("Bonjour", "mispronunciation", 30)], [])
    fr = json.loads(build_user_message(FeedbackInput(**{**data.__dict__, "target_language": "French"})))
    assert fr["target_language"] == "French" and "private" not in json.dumps(fr)
    assert json.loads(build_user_message(data))["target_language"] == "English"  # default, back-compatible
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "أحسنت! راجع «Bonjour»."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "prompt_cache_hit_tokens": 0},
            },
        )

    client = DeepSeekFeedbackClient("k", transport=httpx.MockTransport(handler))
    for lang in ("French", "German"):
        client.generate(FeedbackInput(**{**data.__dict__, "target_language": lang}))
    assert [b["messages"][0]["content"] for b in seen] == [SYSTEM_PROMPT, SYSTEM_PROMPT]  # same prefix: cache hits
    assert json.loads(seen[0]["messages"][1]["content"])["target_language"] == "French"
    assert json.loads(seen[1]["messages"][1]["content"])["target_language"] == "German"


def test_unknown_stored_locale_still_runs():
    assert locales.language_name("fr-FR") == "French" and locales.language_name("xx-XX") == "xx-XX"


def test_bare_language_means_its_main_locale(client, tenant):
    assert (
        locales.canonical("FR") == "fr-FR" and locales.canonical("en") == "en-US" and locales.canonical("pt") == "pt-BR"
    )
    assert set(locales.BARE_LANGUAGE_DEFAULTS.values()) <= set(locales.LOCALES)
    assert submit(client, tenant, "a", locale="de").json()["locale"] == "de-DE"


def test_same_attempt_with_a_different_locale_is_409(client, tenant, db):
    first = submit(client, tenant, locale="fr-FR")
    assert first.status_code == 202
    clash = submit(client, tenant, locale="de-DE")
    assert clash.status_code == 409 and clash.json()["detail"] == "attempt_id reused with a different request"
    assert db.query(Assessment).count() == 1
    assert db.get(Assessment, uuid.UUID(first.json()["id"])).language == "fr-FR"


def test_same_attempt_with_the_same_locale_is_the_same_job(client, tenant, db):
    a = submit(client, tenant, locale="fr-FR").json()
    for same in ("fr-FR", "fr-fr", "fr"):
        again = submit(client, tenant, locale=same)
        assert again.status_code == 202 and again.json()["id"] == a["id"]
    assert submit(client, tenant).json()["id"] == a["id"]  # a retry that omits the locale makes no claim
    assert db.query(Assessment).count() == 1


def test_a_default_locale_job_retried_with_another_locale_is_409(client, tenant):
    a = submit(client, tenant).json()
    assert a["locale"] == "en-US"
    assert submit(client, tenant, locale="en-GB").status_code == 409

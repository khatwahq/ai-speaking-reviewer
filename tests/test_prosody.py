"""Prosody is a paid option per tenant: off by default, en-US only, charged at the higher rate, changes kept."""

import base64
import json
import uuid

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from speaking_reviewer import jobs
from speaking_reviewer.models import TenantSettingChange, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers.azure import AzurePronunciationProvider, estimate_cost_micro_usd
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.test_pipeline import SPEECH, FakeFeedback


def _patch(client, tenant, **body):
    if "prosody_enabled" in body:
        body = {"changed_by": "u-1", **body}
    return client.patch(f"/admin/tenants/{tenant['id']}", json=body, headers=ADMIN)


def _submit(client, tenant, attempt, locale="en-US"):
    data = {"student_ref": "s", "attempt_id": attempt, "reference_text": "the red fox", "locale": locale}
    r = client.post(
        "/v1/assessments", data=data, files={"audio": ("a.wav", SPEECH, "audio/wav")}, headers=tenant["headers"]
    )
    assert r.status_code in (200, 201, 202), r.text
    return r.json()["id"]


def _run(db, best=None):
    """Process one job against a fake Azure; returns the assessment settings that were sent."""
    sent = []

    def answer(request):
        sent.append(json.loads(base64.b64decode(request.headers["Pronunciation-Assessment"])))
        scores = {"AccuracyScore": 70, "FluencyScore": 80, "CompletenessScore": 90, "PronScore": 75}
        nbest = {"Display": "x", "Words": [], **scores, **(best or {})}
        return httpx.Response(200, json={"RecognitionStatus": "Success", "NBest": [nbest]})

    azure = AzurePronunciationProvider("k", "southafricanorth", transport=httpx.MockTransport(answer))
    assert jobs.run_once(db, AssessmentPipeline(azure, get_storage(), FakeFeedback()))
    return sent[0]


def _result(client, tenant, job_id):
    return client.get(f"/v1/assessments/{job_id}", headers=tenant["headers"]).json()


def _entry(db, attempt):
    return db.scalars(select(UsageEntry).where(UsageEntry.idempotency_key == attempt)).one()


def test_rates():
    assert estimate_cost_micro_usd(3_600_000) == 1_000_000
    assert estimate_cost_micro_usd(3_600_000, prosody=True) == 1_300_000


def test_off_by_default_changes_nothing(client, tenant, db):
    assert client.get(f"/admin/tenants/{tenant['id']}", headers=ADMIN).json()["prosody_enabled"] is False
    job = _submit(client, tenant, "a")
    sent = _run(db, {"ProsodyScore": 66.0})  # even if Azure sent one, it was not asked for
    assert "EnableProsodyAssessment" not in sent
    assert _result(client, tenant, job)["scores"]["prosody"] is None
    e = _entry(db, "a")
    assert e.prosody_used is False and e.speech_cost_micro_usd == estimate_cost_micro_usd(e.billed_ms)


@pytest.mark.parametrize("best", [{"ProsodyScore": 66.4}, {"PronunciationAssessment": {"ProsodyScore": 66.4}}])
def test_on_is_requested_returned_and_charged(client, tenant, db, best):
    assert _patch(client, tenant, prosody_enabled=True).json()["prosody_enabled"] is True
    job = _submit(client, tenant, "a")
    assert _run(db, best)["EnableProsodyAssessment"] == "True"
    assert _result(client, tenant, job)["scores"]["prosody"] == 66
    e = _entry(db, "a")
    assert e.prosody_used is True and e.speech_cost_micro_usd == estimate_cost_micro_usd(e.billed_ms, prosody=True)
    assert e.cost_micro_usd == e.speech_cost_micro_usd + e.feedback_cost_micro_usd
    row = client.get("/admin/reports/costs", headers=ADMIN).json()["rows"][0]
    assert row["speech_micro_usd"] == e.speech_cost_micro_usd  # the report already carries the higher rate


def test_a_missing_score_is_null_but_still_charged(client, tenant, db):
    _patch(client, tenant, prosody_enabled=True)
    job = _submit(client, tenant, "a")
    _run(db)
    assert _result(client, tenant, job)["scores"]["prosody"] is None
    assert _entry(db, "a").prosody_used is True


def test_other_locales_are_assessed_without_it_at_the_normal_rate(client, tenant, db):
    _patch(client, tenant, prosody_enabled=True)
    for locale in ("fr-FR", "en-GB"):
        _submit(client, tenant, locale, locale)
        assert "EnableProsodyAssessment" not in _run(db)
        e = _entry(db, locale)
        assert e.prosody_used is False and e.speech_cost_micro_usd == estimate_cost_micro_usd(e.billed_ms)


def test_the_choice_is_fixed_when_the_attempt_is_submitted(client, tenant, db):
    _submit(client, tenant, "before")
    _patch(client, tenant, prosody_enabled=True)
    assert "EnableProsodyAssessment" not in _run(db)
    _submit(client, tenant, "after")
    _patch(client, tenant, prosody_enabled=False)
    assert _run(db)["EnableProsodyAssessment"] == "True"
    assert (_entry(db, "before").prosody_used, _entry(db, "after").prosody_used) == (False, True)


def test_one_tenant_does_not_switch_another(client, tenant):
    body = {"slug": "beta", "name": "Beta", "prosody_enabled": True, "changed_by": "u-1"}
    other = client.post("/admin/tenants", json=body, headers=ADMIN)
    assert other.status_code == 201 and other.json()["prosody_enabled"] is True
    listed = {t["slug"]: t["prosody_enabled"] for t in client.get("/admin/tenants", headers=ADMIN).json()}
    assert listed == {"acme": False, "beta": True}


def test_every_real_change_is_kept_with_who_made_it(client, tenant, db):
    _patch(client, tenant, prosody_enabled=True, changed_by="u-7")
    _patch(client, tenant, prosody_enabled=True, changed_by="u-8")  # no change
    _patch(client, tenant, name="Acme 2", changed_by="u-9")  # another field: prosody is untouched
    assert _patch(client, tenant, prosody_enabled=False).json()["name"] == "Acme 2"
    changes = db.scalars(select(TenantSettingChange).order_by(TenantSettingChange.created_at)).all()
    assert [(c.tenant_id, c.setting, c.old_value, c.new_value, c.changed_by) for c in changes] == [
        (uuid.UUID(tenant["id"]), "prosody_enabled", "false", "true", "u-7"),
        (uuid.UUID(tenant["id"]), "prosody_enabled", "true", "false", "u-1"),
    ]


def test_only_the_admin_can_change_it_and_only_with_a_real_boolean(client, tenant):
    for bad in ("yes", 1, "true"):
        assert _patch(client, tenant, prosody_enabled=bad).status_code == 422
    url = f"/admin/tenants/{tenant['id']}"
    assert client.patch(url, json={"prosody_enabled": True}, headers=tenant["headers"]).status_code in (401, 403)


def test_a_prosody_change_must_name_who_made_it(client, tenant, db):
    url = f"/admin/tenants/{tenant['id']}"
    for body in (
        {"prosody_enabled": True},
        {"prosody_enabled": False},
        {"prosody_enabled": True, "changed_by": None},
        {"prosody_enabled": True, "changed_by": "   "},
    ):
        assert client.patch(url, json=body, headers=ADMIN).status_code == 422, body
    new = {"slug": "beta", "name": "Beta"}
    assert client.post("/admin/tenants", json={**new, "prosody_enabled": True}, headers=ADMIN).status_code == 422
    # Everything that does not touch prosody works as before, without a name.
    assert client.patch(url, json={"name": "Acme 2"}, headers=ADMIN).json()["prosody_enabled"] is False
    assert client.post("/admin/tenants", json={**new, "prosody_enabled": False}, headers=ADMIN).status_code == 201
    assert db.scalars(select(TenantSettingChange)).all() == []


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE tenant_setting_changes SET changed_by = 'someone else'",
        "DELETE FROM tenant_setting_changes",
        "TRUNCATE tenant_setting_changes",
        "TRUNCATE tenants CASCADE",
    ],
)
def test_the_database_refuses_to_rewrite_the_history(client, tenant, db, statement):
    _patch(client, tenant, prosody_enabled=True, changed_by="u-7")
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(statement))
    db.rollback()
    assert [c.changed_by for c in db.scalars(select(TenantSettingChange))] == ["u-7"]


def test_the_database_refuses_an_unnamed_change(tenant, db):
    change = {"setting": "prosody_enabled", "old_value": "false", "new_value": "true"}
    db.add(TenantSettingChange(tenant_id=uuid.UUID(tenant["id"]), **change))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

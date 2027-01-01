"""A teacher's recording in, the start and end of each word out (docs/PRONUNCIATION.md, section 1)."""

import importlib.util
import json
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from speaking_reviewer import health, jobs, ledger, runtime, uncharged, word_times, worker
from speaking_reviewer.models import Assessment, AssessmentStatus, Reference, Tenant, UnchargedSpend, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import (
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
    ProviderWaitError,
)
from speaking_reviewer.providers.audio import cut_from_start_ms, prepare_audio
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.azure_free import AzureFreeTier
from speaking_reviewer.storage import get_storage
from tests import test_assessments
from tests.conftest import ADMIN
from tests.providers.helpers import make_wav
from tests.test_tenant_contract import other_tenant

ROOT = Path(__file__).parents[1]
MIN = 60_000
SPEECH = make_wav(lead_ms=1000, tone_ms=1000, trail_ms=500)
CUT = 850  # one second of silence less the 150 ms that stay
CLIP_MS = prepare_audio(SPEECH)[1]
TEXT = "The well-known red fox."


def send(client, tenant, ref="q-1", audio=SPEECH, reference_text=TEXT, **data):
    data = {"reference_id": ref, "reference_text": reference_text, **data}
    files = {"audio": ("a.wav", audio, "audio/wav")}
    return client.post("/v1/references", data=data, files=files, headers=tenant["headers"])


def get(client, tenant, job_id):
    return client.get(f"/v1/references/{job_id}", headers=tenant["headers"]).json()


def said(word, start=None, ms=100, kind="None"):
    entry = {"Word": word, "AccuracyScore": 90.0, "ErrorType": kind}
    return entry if start is None else entry | {"Offset": start * 10_000, "Duration": ms * 10_000}


HEARD = [said("the", 150), said("well", 300), said("known", 400, 200), said("red", 0, 0, "Omission"), said("fox", 900)]


def azure(words=HEARD, status=200, **top):
    best = {"Display": "x", "AccuracyScore": 90.0, "FluencyScore": 90.0, "CompletenessScore": 90.0, "Words": words}
    reply = {"RecognitionStatus": "Success", "NBest": [best]} | top
    return AzurePronunciationProvider(
        "fake", "testregion", transport=httpx.MockTransport(lambda _: httpx.Response(status, json=reply))
    )


class NoFeedback:
    def generate(self, data):
        raise AssertionError("no text is written for a teacher's recording")


def pipe(provider, **over):
    return AssessmentPipeline(provider, get_storage(), NoFeedback(), lost=uncharged.record, **over).reference


def run(db, provider, now=None, **over):
    return jobs.run_once(db, pipe(provider, **over), now, model=Reference)


def ledger_rows(db):
    db.rollback()
    return db.scalars(select(UsageEntry)).all()


def lost(db):
    db.rollback()
    return [(u.provider, u.kind, u.micro_usd) for u in db.scalars(select(UnchargedSpend))]


# ---- the answer ----------------------------------------------------------------------------------------------


def test_the_times_are_in_the_file_that_was_sent(client, tenant, db):
    r = send(client, tenant)
    assert r.status_code == 202
    body = r.json()
    assert (body["status"], body["reference_id"], body["locale"], body["error"]) == ("queued", "q-1", "en-US", "")
    assert body["duration_ms"] == 2500
    assert [w["word"] for w in body["words"]] == ["The", "well-known", "red", "fox."]
    assert {w["start_ms"] for w in body["words"]} == {None}
    assert run(db, azure())
    done = get(client, tenant, body["id"])
    assert (done["status"], done["error"], done["duration_ms"]) == ("done", "", 2500)
    assert done["words"] == [
        {"index": 0, "word": "The", "start_ms": CUT + 150, "end_ms": CUT + 250},
        {"index": 1, "word": "well-known", "start_ms": CUT + 300, "end_ms": CUT + 600},
        {"index": 2, "word": "red", "start_ms": None, "end_ms": None},
        {"index": 3, "word": "fox.", "start_ms": CUT + 900, "end_ms": CUT + 1000},
    ]


@pytest.mark.parametrize("lead", [0, 100, 150, 1000])
def test_the_silence_cut_from_the_start(lead):
    wav = make_wav(lead_ms=lead, tone_ms=1000, trail_ms=0)
    assert cut_from_start_ms(wav) == max(lead - 150, 0) == 1000 + lead - prepare_audio(wav)[1]


def test_the_answer_fits_the_schema_file(client, tenant, db):
    spec = json.loads((ROOT / "docs/pronunciation.schema.json").read_text())["$defs"]["reference"]
    body = send(client, tenant).json()
    run(db, azure())
    for answer in (body, get(client, tenant, body["id"])):
        assert set(answer) == set(spec["required"]) == set(spec["properties"])
        assert answer["status"] in spec["properties"]["status"]["enum"]
        assert answer["error"] in spec["properties"]["error"]["enum"]
        assert all(set(w) == set(spec["properties"]["words"]["items"]["required"]) for w in answer["words"])


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"audio": b""}, 422),
        ({"audio": b"OggS" + bytes(100)}, 415),
        ({"audio": make_wav(rate=8000)}, 415),
        ({"audio": make_wav(tone_ms=33_000)}, 413),
        ({"audio": make_wav(lead_ms=0, tone_ms=30_500, trail_ms=0)}, 413),  # more than 30 s of speech
        ({"reference_text": " - ... "}, 422),
        ({"reference_text": "a" * 2001}, 422),
        ({"ref": "x" * 129}, 422),
        ({"locale": "xx-XX"}, 422),
    ],
)
def test_what_is_refused(client, tenant, db, over, code):
    assert send(client, tenant, **over).status_code == code
    assert db.scalars(select(Reference)).all() == []


def test_a_tenant_sees_only_its_own(client, tenant):
    mine = send(client, tenant).json()["id"]
    other = other_tenant(client)
    assert client.get(f"/v1/references/{mine}", headers=other["headers"]).status_code == 404
    assert client.get(f"/v1/references/{mine}").status_code == 401
    theirs = send(client, other)
    assert theirs.status_code == 202 and theirs.json()["id"] != mine
    assert client.get(f"/v1/assessments/{mine}", headers=tenant["headers"]).status_code == 404


# ---- failures ------------------------------------------------------------------------------------------------


def test_a_silent_recording_asks_nobody(client, tenant, db):
    job = send(client, tenant, audio=make_wav(amp=0)).json()["id"]
    run(db, azure(status=500))
    assert (get(client, tenant, job)["status"], get(client, tenant, job)["error"]) == ("failed", "no_speech")
    assert ledger_rows(db) == [] and lost(db) == []


@pytest.mark.parametrize("status", ["NoMatch", "InitialSilenceTimeout", "BabbleTimeout"])
def test_no_speech_heard_by_azure_is_paid_by_us(client, tenant, db, status):
    job = send(client, tenant).json()["id"]
    run(db, azure(RecognitionStatus=status))
    assert get(client, tenant, job)["error"] == "no_speech"
    assert ledger_rows(db) == [] and lost(db) == [("azure_speech", "failed_call", round(CLIP_MS / 3.6))]


@pytest.mark.parametrize(("read", "error"), [(1, "does_not_match"), (2, "")])
def test_fewer_than_half_of_the_words_is_another_sentence(client, tenant, db, read, error):
    words = [said(w, 100 * n, kind="None" if n < read else "Omission") for n, w in enumerate("abcd")]
    job = send(client, tenant, reference_text="a b c d").json()["id"]
    run(db, azure([*words, said("other", 700, kind="Insertion")]))
    body = get(client, tenant, job)
    assert (body["status"], body["error"]) == ("failed" if error else "done", error)
    assert len(ledger_rows(db)) == (0 if error else 1)
    assert [k for _, k, _ in lost(db)] == (["failed_call"] if error else [])
    if error:
        assert {w["start_ms"] for w in body["words"]} == {None} and len(body["words"]) == 4


def test_an_answer_without_any_time_is_not_charged(client, tenant, db):
    job = send(client, tenant, reference_text="a b").json()["id"]
    run(db, azure([said("a"), said("b")]))
    assert get(client, tenant, job)["error"] == "not_available"
    assert ledger_rows(db) == [] and [k for _, k, _ in lost(db)] == ["failed_call"]


def test_it_is_given_up_after_the_same_tries_as_an_assessment(client, tenant, db):
    job = send(client, tenant).json()["id"]
    now = datetime.now(UTC)
    for n in range(jobs.MAX_RUNS):
        assert (get(client, tenant, job)["status"], get(client, tenant, job)["error"]) == ("queued", "")
        assert run(db, azure(status=503), now + timedelta(hours=n))
    body = get(client, tenant, job)
    assert (body["status"], body["error"]) == ("failed", "not_available")
    assert ledger_rows(db) == [] and lost(db) == []


def test_a_refused_recording_fails_without_a_charge(client, tenant, db):
    job = send(client, tenant).json()["id"]
    run(db, azure(status=400))
    assert get(client, tenant, job)["error"] == "not_available" and ledger_rows(db) == []


# ---- the same request again ----------------------------------------------------------------------------------


def test_the_same_request_is_the_same_object_and_charged_once(client, tenant, db):
    first = send(client, tenant).json()
    assert send(client, tenant, locale="en-us").json() == first
    run(db, azure())
    again = send(client, tenant)
    assert again.status_code == 202 and again.json() == get(client, tenant, first["id"])
    assert again.json()["status"] == "done"
    assert not run(db, azure(), datetime.now(UTC) + timedelta(days=1))
    assert len(ledger_rows(db)) == 1 and len(db.scalars(select(Reference)).all()) == 1


@pytest.mark.parametrize(
    "other", [{"reference_text": "The red fox."}, {"locale": "en-GB"}, {"audio": make_wav(tone_ms=900)}]
)
def test_other_content_under_the_same_id_is_409(client, tenant, db, other):
    first = send(client, tenant).json()
    assert send(client, tenant, **other).status_code == 409
    assert get(client, tenant, first["id"]) == first


def test_a_repeat_is_answered_when_the_minutes_are_gone(client, tenant, db):
    first = send(client, tenant).json()
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "all", 100 * MIN)
    assert send(client, tenant).json() == first
    r = send(client, tenant, ref="q-2")
    assert (r.status_code, r.json()["detail"]) == (429, "tenant_quota_exceeded")


# ---- money ---------------------------------------------------------------------------------------------------


def test_the_pool_pays_and_no_student(client, tenant, db):
    # The same id as an attempt: the two never share a ledger key.
    job = send(client, tenant, ref="att-1").json()["id"]
    test_assessments.submit(client, tenant, attempt="att-1")
    jobs.run_once(db, lambda _: test_assessments.outcome())
    run(db, azure())
    attempt, entry = sorted(ledger_rows(db), key=lambda e: e.kind)
    assert (attempt.kind, attempt.student_ref, attempt.billed_ms) == ("attempt", "stu-1", 1000)
    assert (entry.kind, entry.student_ref, entry.billed_ms) == ("reference", None, CLIP_MS)
    assert entry.idempotency_key == f"reference/{job}"
    assert entry.cost_micro_usd == entry.speech_cost_micro_usd == round(CLIP_MS / 3.6)
    assert (entry.feedback_provider, entry.feedback_cost_micro_usd, entry.storage_bytes) == ("", 0, len(SPEECH))
    h = tenant["headers"]
    assert client.get("/v1/quota", headers=h).json()["tenant_used_ms"] == CLIP_MS + 1000
    assert client.get("/v1/students/stu-1/quota", headers=h).json()["student_used_ms"] == 1000
    bulk = client.get("/v1/students/quota?refs=stu-1", headers=h).json()
    assert (bulk["tenant_used_ms"], bulk["results"][0]["student_used_ms"]) == (CLIP_MS + 1000, 1000)


def test_a_waiting_recording_holds_the_pool_but_no_student(client, tenant, db):
    send(client, tenant)
    tenant_id = uuid.UUID(tenant["id"])
    assert ledger.reserved(db, tenant_id, "stu-1") == (ledger.RESERVED_MS_PER_JOB, 0)
    ledger.charge(db, tenant_id, "stu-2", "most", 100 * MIN - ledger.RESERVED_MS_PER_JOB)
    with pytest.raises(ledger.TenantQuotaExceeded):
        ledger.check(db, db.get(Tenant, tenant_id), "stu-1", 1)
    assert test_assessments.submit(client, tenant).json()["detail"] == "tenant_quota_exceeded"
    assert send(client, tenant, ref="q-2").status_code == 429


def test_the_reports(client, tenant, db):
    """Left out of students, attempts and activity; counted in the client's minutes and our costs, and shown apart."""
    send(client, tenant)
    run(db, azure())
    cost = round(CLIP_MS / 3.6)
    today = datetime.now(UTC).date()
    days = {"from": str(today - timedelta(days=1)), "to": str(today + timedelta(days=1))}
    cycles = {"from": str(today - timedelta(days=40)), "to": str(today)}

    def ask(path, **params):
        return client.get(f"/admin/{path}", params=params, headers=ADMIN).json()

    def check(attempts, ms, micro_usd, students):
        usage = ask(f"tenants/{tenant['id']}/usage")
        assert (usage["attempts"], usage["billed_ms"], usage["cost_micro_usd"]) == (attempts, ms, micro_usd)
        totals = ask("reports/usage", **cycles)["totals"]
        assert (totals["attempts"], totals["billed_ms"], totals["cost_micro_usd"]) == (attempts, ms, micro_usd)
        costs = ask("reports/costs")["totals"]
        assert (costs["attempts"], costs["billed_ms"], costs["cost_micro_usd"]) == (attempts, ms, micro_usd)
        assert (costs["speech_micro_usd"], costs["unsplit_micro_usd"]) == (cost, micro_usd - cost)
        assert costs["feedback"] == []
        assert costs["references"] == {"count": 1, "billed_ms": CLIP_MS, "cost_micro_usd": cost}
        spend = ask("reports/provider-spend", **days)
        assert (spend["providers"][0]["total_micro_usd"], spend["providers"][0]["uncharged_micro_usd"]) == (cost, 0)
        activity = ask("reports/activity", **days)["tenants"][0]
        seen = {"students": students, "attempts": attempts, "billed_ms": ms - CLIP_MS}
        assert activity["total"] == activity["last_30d"] == seen
        assert [{k: d[k] for k in seen} for d in activity["days"]] == ([seen] if attempts else [])

    check(0, CLIP_MS, cost, 0)
    old = ledger.Measurements(cost_micro_usd=7)  # an attempt from before the cost was split
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "a", 5000, old)
    check(1, CLIP_MS + 5000, cost + 7, 1)


def test_the_ledger_refuses_a_kind_that_does_not_fit(tenant, db):
    row = {"tenant_id": uuid.UUID(tenant["id"]), "cycle_start": datetime.now(UTC).date(), "billed_ms": 1}
    for n, bad in enumerate(({"kind": "reference", "student_ref": "s"}, {"kind": "attempt"}, {"kind": "x"})):
        db.add(UsageEntry(**row, **bad, idempotency_key=str(n)))
        with pytest.raises(IntegrityError, match="ck_ledger_kind"):
            db.commit()
        db.rollback()


def test_a_late_result_is_not_charged_twice(client, tenant, db):
    send(client, tenant)
    start = datetime.now(UTC)

    def slow(job):  # another worker takes the job over and finishes it first
        sessions = worker.get_session()
        assert run(next(sessions), azure(), start + jobs.LEASE + timedelta(seconds=1))
        sessions.close()
        return pipe(azure())(job)

    jobs.run_once(db, slow, start, model=Reference)
    assert len(ledger_rows(db)) == 1
    assert lost(db) == [("azure_speech", "dropped_result", round(CLIP_MS / 3.6))]


def test_a_failed_charge_leaves_no_result(client, tenant, db, monkeypatch):
    job = send(client, tenant).json()["id"]
    with monkeypatch.context() as m:
        m.setattr(jobs.ledger, "charge", lambda *a, **k: 1 / 0)
        run(db, azure())
    assert get(client, tenant, job)["status"] == "queued" and ledger_rows(db) == []
    assert [k for _, k, _ in lost(db)] == ["dropped_result"]
    run(db, azure(), datetime.now(UTC) + timedelta(hours=1))
    assert get(client, tenant, job)["status"] == "done" and len(ledger_rows(db)) == 1


# ---- the queue -----------------------------------------------------------------------------------------------


def work(tier=None, rounds=3):
    """The worker's own loop; returns what it took, in order."""
    stop, left, took = threading.Event(), [rounds], []
    references = pipe(tier or azure())

    def wait(_=None):
        left[0] -= 1
        if left[0] <= 0:
            stop.set()

    def student(job):
        took.append(job.attempt_id)
        return test_assessments.outcome()

    def teacher(job):
        took.append(job.reference_id)
        return references(job)

    stop.wait = wait
    worker.run(student, stop, teacher)
    return took


def test_students_go_first(client, tenant, db):
    send(client, tenant)
    for n in range(2):
        test_assessments.submit(client, tenant, attempt=f"a{n}")
    assert jobs.claim_next(db, model=Reference) is None
    assert work() == ["a0", "a1", "q-1"]


def test_a_student_who_is_not_due_does_not_hold_it_up(client, tenant, db):
    test_assessments.submit(client, tenant)
    db.scalars(select(Assessment)).one().next_run_at = datetime.now(UTC) + timedelta(minutes=5)
    db.commit()
    send(client, tenant)
    assert work() == ["q-1"]


def test_both_queues_share_the_limit(client, tenant, db):
    send(client, tenant)
    test_assessments.submit(client, tenant, attempt="a0")
    assert jobs.claim_next(db, limit=1).attempt_id == "a0"
    assert jobs.claim_next(db, limit=1, model=Reference) is None
    assert jobs.claim_next(db, limit=2, model=Reference).reference_id == "q-1"
    test_assessments.submit(client, tenant, attempt="a1")
    assert jobs.claim_next(db, limit=2) is None
    assert jobs.claim_next(db, limit=3).attempt_id == "a1"


def test_it_waits_while_the_service_is_paused(client, tenant, db):
    job = send(client, tenant).json()["id"]
    changes = {"service.state": "paused", "service.message": "\u0627\u0633\u062a\u0646\u0649"}
    body = {"version": 0, "changed_by": "ops", "changes": changes}
    assert client.patch("/admin/settings", json=body, headers=ADMIN).status_code == 200
    assert send(client, tenant, ref="q-2").status_code == 202
    assert work() == [] and get(client, tenant, job)["status"] == "queued"
    body = {"version": 1, "changed_by": "ops", "changes": {"service.state": "on"}}
    client.patch("/admin/settings", json=body, headers=ADMIN)
    runtime.forget()
    assert work() == ["q-1", "q-2"]


@pytest.mark.parametrize(
    "error", [ProviderWaitError("no free minutes"), ProviderWaitError("429", "rate_limited"), ProviderAuthError("401")]
)
def test_what_makes_an_assessment_wait_makes_it_wait_too(client, tenant, db, error):
    job = send(client, tenant).json()["id"]
    now = datetime.now(UTC)
    broken = type("Broken", (), {"name": "azure", "assess": lambda *a, **k: (_ for _ in ()).throw(error)})()
    for n in range(jobs.MAX_RUNS * 2):
        assert run(db, broken, now + timedelta(hours=n))
    row = db.scalars(select(Reference).execution_options(populate_existing=True)).one()
    assert (row.status, row.waiting, row.runs) == (AssessmentStatus.QUEUED, True, row.free_runs)
    assert client.get("/admin/providers", headers=ADMIN).json()["providers"][0]["waiting"] == 1
    assert run(db, azure(), now + timedelta(days=9))
    assert get(client, tenant, job)["status"] == "done"
    assert client.get("/admin/providers", headers=ADMIN).json()["providers"][0]["waiting"] == 0


def test_a_missing_key_of_the_chosen_tier_makes_it_wait(client, tenant, db):
    send(client, tenant)

    def none(_):
        raise ProviderPermanentError("not configured")

    run(db, azure(), provider_for=none)
    assert db.scalars(select(Reference)).one().waiting


def test_it_respects_and_starts_the_shared_429_pause(client, tenant, db):
    send(client, tenant)
    now = datetime.now(UTC)
    run(db, azure(status=429), now, pause=health.SHARED_PAUSE)
    assert health.pause_seconds("azure_speech") > 0
    asked = []
    provider = AzurePronunciationProvider("fake", "testregion", transport=httpx.MockTransport(asked.append))
    assert run(db, provider, now + timedelta(hours=1), pause=health.SHARED_PAUSE)
    assert asked == [] and db.scalars(select(Reference)).one().status == AssessmentStatus.QUEUED


def test_the_free_tier_counts_it_and_stops_at_its_guard(client, tenant, db):
    tier = AzureFreeTier(azure(), None, CLIP_MS)
    first, second = (send(client, tenant, ref=f"q-{n}").json()["id"] for n in range(2))
    assert run(db, tier) and run(db, tier)
    assert (get(client, tenant, first)["status"], get(client, tenant, second)["status"]) == ("done", "queued")
    (entry,) = ledger_rows(db)
    assert (entry.billed_ms, entry.cost_micro_usd) == (CLIP_MS, 0)


def test_a_dead_worker_does_not_keep_it(client, tenant, db):
    job = send(client, tenant).json()["id"]
    now = datetime.now(UTC)
    assert jobs.claim_next(db, now, model=Reference) is not None
    assert get(client, tenant, job)["status"] == "queued"  # being processed is no state of its own here
    assert not run(db, azure(), now + timedelta(minutes=1))
    assert run(db, azure(), now + jobs.LEASE + timedelta(seconds=1))
    assert get(client, tenant, job)["status"] == "done"


def test_a_transient_error_is_not_shown(client, tenant, db):
    job = send(client, tenant).json()["id"]
    error = ProviderTransientError("azure returned HTTP 500", "server_error")
    broken = type("Broken", (), {"name": "azure", "assess": lambda *a, **k: (_ for _ in ()).throw(error)})()
    run(db, broken)
    assert (get(client, tenant, job)["status"], get(client, tenant, job)["error"]) == ("queued", "")


# ---- the database --------------------------------------------------------------------------------------------


def test_the_migration_cannot_be_taken_back():
    path = ROOT / "alembic/versions/0021_references.py"
    spec = importlib.util.spec_from_file_location("m0021", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(RuntimeError):
        module.downgrade()


def test_the_recording_is_kept(client, tenant, db):
    send(client, tenant)
    run(db, azure())
    row = db.scalars(select(Reference)).one()
    assert get_storage().read(row.audio_path) == SPEECH and row.audio_path.startswith(tenant["id"])


def failed(client, tenant, db, ref, error="does_not_match", minutes_ago=1.0):
    assert send(client, tenant, ref=ref).status_code == 202
    ended = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    db.execute(
        update(Reference)
        .where(Reference.reference_id == ref)
        .values(status=AssessmentStatus.FAILED, error=error, completed_at=ended)
    )
    db.commit()


def refused(client, tenant):
    """The seconds to wait."""
    r = send(client, tenant, ref="q-next")
    assert (r.status_code, r.json()["detail"]) == (429, "too_many_references")
    return int(r.headers["Retry-After"])


def test_ten_useless_recordings_an_hour_then_a_pause_for_this_client_only(client, tenant, db):
    failed(client, tenant, db, "azure", error="azure returned HTTP 400")  # not the teacher's fault
    failed(client, tenant, db, "old", minutes_ago=61)
    for n in range(10):
        error = ("no_speech", "does_not_match", word_times.NONE_PLACED)[n % 3]
        failed(client, tenant, db, f"q-{n}", error, minutes_ago=50 - n)
    assert 595 <= refused(client, tenant) <= 600  # until the oldest is an hour old
    assert send(client, tenant, ref="q-0").json()["error"] == "no_speech"  # an answer already given stays readable
    assert test_assessments.submit(client, tenant).status_code == 202  # students are not touched

    made = client.post("/admin/tenants", json={"slug": "beta", "name": "Beta", "pool_minutes": 9}, headers=ADMIN).json()
    key = client.post(f"/admin/tenants/{made['id']}/keys", json={"label": "x"}, headers=ADMIN).json()["key"]
    assert send(client, {"headers": {"X-Api-Key": key}}).status_code == 202


def test_a_burst_does_not_pass_before_the_first_failure(client, tenant, db):
    codes, start = [], threading.Barrier(15)

    def one(n):
        start.wait()
        codes.append(send(client, tenant, ref=f"b-{n}").status_code)

    threads = [threading.Thread(target=one, args=(n,)) for n in range(15)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sorted(codes) == [202] * 10 + [429] * 5
    assert refused(client, tenant) == 60  # nothing has failed yet: some must be finished first
    run(db, azure())  # one is good: its place is free again
    assert send(client, tenant, ref="b-more").status_code == 202


def test_open_and_failed_ones_share_the_ten_places(client, tenant, db):
    for n in range(6):
        failed(client, tenant, db, f"f-{n}", minutes_ago=30 - n)
    for n in range(4):
        assert send(client, tenant, ref=f"o-{n}").status_code == 202
    assert 1795 <= refused(client, tenant) <= 1800

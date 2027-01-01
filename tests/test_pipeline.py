import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from speaking_reviewer import jobs, worker
from speaking_reviewer.feedback import FeedbackResult
from speaking_reviewer.models import Assessment, AssessmentStatus, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import (
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
    WordResult,
)
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.stub import FakeProvider
from speaking_reviewer.storage import get_storage
from tests.feedback.replies import SUMMARY, reply
from tests.providers.helpers import make_wav

SPEECH = make_wav(lead_ms=500, tone_ms=1000, trail_ms=500)


class FakeFeedback:
    def __init__(self):
        self.seen = []

    def generate(self, data):
        self.seen.append(data)
        return FeedbackResult(reply(), "deepseek", 10, 20, 30, 7)


def submit(client, tenant, audio=SPEECH, attempt="att-1"):
    data = {"student_ref": "stu-1", "attempt_id": attempt, "reference_text": "the red fox"}
    files = {"audio": ("a.wav", audio, "audio/wav")}
    return client.post("/v1/assessments", data=data, files=files, headers=tenant["headers"])


def azure(handler=None):
    def answer(request):
        # The documented REST shape: scores flat on NBest and on each word.
        words = [
            {"Word": "the", "AccuracyScore": 95.0, "ErrorType": "None"},
            {"Word": "um", "AccuracyScore": 0.0, "ErrorType": "Insertion"},
            {"Word": "red", "AccuracyScore": 0.0, "ErrorType": "Omission"},
            {"Word": "fox", "AccuracyScore": 41.0, "ErrorType": "Mispronunciation"},
        ]
        best = {"Display": "The um fox.", "AccuracyScore": 70.4, "FluencyScore": 80.0, "CompletenessScore": 67.0}
        return httpx.Response(
            200, json={"RecognitionStatus": "Success", "NBest": [{**best, "PronScore": 72.6, "Words": words}]}
        )

    return AzurePronunciationProvider("test-key", "testregion", transport=httpx.MockTransport(handler or answer))


def test_submit_to_result_and_one_charge(client, tenant, db):
    sent = []

    def handler(request):
        sent.append(len(request.content))
        return azure()._transport.handler(request)

    job_id = submit(client, tenant).json()["id"]
    feedback = FakeFeedback()
    assert jobs.run_once(db, AssessmentPipeline(azure(handler), get_storage(), feedback))
    body = client.get(f"/v1/assessments/{job_id}", headers=tenant["headers"]).json()
    assert body["status"] == "done" and body["error"] == ""
    assert body["scores"] == {"accuracy": 70, "fluency": 80, "completeness": 67, "overall": 73, "prosody": None}
    assert all(e.pop("explanation") for e in body["word_errors"])  # one Arabic sentence per wrong word (generic here)
    assert body["word_errors"] == [
        {"word": "um", "type": "insertion", "index": 1, "note": None},
        {"word": "red", "type": "omission", "index": 1, "note": None},
        {"word": "fox", "type": "mispronunciation", "index": 2, "note": None},
    ]
    assert SUMMARY in body["evaluation"] and body["transcript"] == "The um fox."
    assert sent[0] < len(SPEECH)  # trimmed once, by the provider
    entry = db.scalars(select(UsageEntry)).one()
    assert entry.idempotency_key == "att-1" and entry.student_ref == "stu-1" and entry.provider == "azure"
    assert body["billed_seconds"] == entry.billed_ms / 1000 and 1.0 <= body["billed_seconds"] <= 1.4
    assert (entry.deepseek_tokens_cached, entry.deepseek_tokens_uncached, entry.deepseek_tokens_out) == (10, 20, 30)
    assert (entry.feedback_provider, entry.feedback_tokens_cached, entry.feedback_tokens_in) == ("deepseek", 10, 20)
    assert entry.feedback_tokens_out == 30
    assert entry.cost_micro_usd > 7 and entry.storage_bytes == len(SPEECH)
    assert entry.feedback_cost_micro_usd == 7 and entry.speech_cost_micro_usd == entry.cost_micro_usd - 7
    assert feedback.seen[0].transcript == "The um fox."


def test_unfinished_result_fields_are_empty(client, tenant):
    body = submit(client, tenant).json()
    assert body["scores"] is None and body["word_errors"] == [] and body["billed_seconds"] is None
    assert body["evaluation"] is None and body["transcript"] is None


def test_overall_without_a_provider_score_is_the_mean(client, tenant, db):
    job_id = submit(client, tenant).json()["id"]
    jobs.run_once(db, AssessmentPipeline(FakeProvider(90, 60, 100), get_storage(), FakeFeedback()))
    assert client.get(f"/v1/assessments/{job_id}", headers=tenant["headers"]).json()["scores"]["overall"] == 83


@pytest.mark.parametrize(
    "audio",
    [make_wav(rate=8000), make_wav(rate=44100), make_wav(channels=2), b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 80],
)
def test_wrong_audio_is_refused_before_it_holds_quota(client, tenant, db, audio):
    client.put("/v1/students/stu-1/limit", json={"minutes": 1}, headers=tenant["headers"])
    assert submit(client, tenant, audio=audio).status_code == 415
    assert db.scalars(select(Assessment)).all() == []


def test_rejected_provider_key_never_uses_up_the_runs(client, tenant, db):
    submit(client, tenant)
    broken = AssessmentPipeline(FakeProvider(error=ProviderAuthError("azure returned HTTP 401")), get_storage())
    now = datetime.now(UTC)
    for _ in range(jobs.MAX_RUNS * 3):
        now += timedelta(hours=1)
        assert jobs.run_once(db, broken, now)
    job = db.scalars(select(Assessment).execution_options(populate_existing=True)).one()
    assert job.status == AssessmentStatus.QUEUED and job.next_run_at == now + jobs.BLOCKED_DELAY
    assert db.scalars(select(UsageEntry)).all() == []
    # once the key is fixed, the other failures still get their full number of runs
    down = AssessmentPipeline(FakeProvider(error=ProviderTransientError("503")), get_storage())
    for run in range(jobs.MAX_RUNS):
        now += timedelta(hours=1)
        assert jobs.run_once(db, down, now)
        db.refresh(job)
        assert (job.status == AssessmentStatus.FAILED) == (run == jobs.MAX_RUNS - 1)


@pytest.mark.parametrize(
    ("error", "status"),
    [(ProviderTransientError("x"), AssessmentStatus.QUEUED), (ProviderPermanentError("x"), AssessmentStatus.FAILED)],
)
def test_provider_errors_map_to_retry_or_fail_without_a_charge(client, tenant, db, error, status):
    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(FakeProvider(error=error), get_storage()))
    assert db.scalars(select(Assessment).execution_options(populate_existing=True)).one().status == status
    assert db.scalars(select(UsageEntry)).all() == []


def test_a_failed_charge_is_retried_at_once_and_leaves_no_result(client, tenant, db, monkeypatch):
    submit(client, tenant)

    def broken(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(jobs.ledger, "charge", broken)
    pipeline = AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback())
    now = datetime.now(UTC)
    assert jobs.run_once(db, pipeline, now)  # no exception, no job left "processing" until the lease runs out
    job = db.scalars(select(Assessment).execution_options(populate_existing=True)).one()
    assert job.status == AssessmentStatus.QUEUED and job.result is None and job.next_run_at > now
    assert job.error == "RuntimeError while charging" and job.locked_at is None
    assert db.scalars(select(UsageEntry)).all() == []
    for _ in range(jobs.MAX_RUNS):  # bounded: a ledger that stays broken ends in "failed", not an endless loop
        now += timedelta(hours=1)
        jobs.run_once(db, pipeline, now)
    job = db.scalars(select(Assessment).execution_options(populate_existing=True)).one()
    assert job.status == AssessmentStatus.FAILED and db.scalars(select(UsageEntry)).all() == []
    monkeypatch.undo()


def test_over_long_recording_is_refused_with_413_before_it_holds_quota(client, tenant, db):
    too_long = make_wav(lead_ms=0, tone_ms=33000, trail_ms=0)  # over 30 s + 2 s tolerance
    r = submit(client, tenant, audio=too_long)
    assert r.status_code == 413 and "32 s" in r.json()["detail"]
    assert db.scalars(select(Assessment)).all() == []
    assert (
        submit(client, tenant, audio=make_wav(lead_ms=0, tone_ms=31000, trail_ms=0)).status_code == 202
    )  # within tolerance


def test_a_stale_run_is_not_charged(client, tenant, db):
    submit(client, tenant)
    pipeline = AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback())
    start = datetime.now(UTC)

    def slow(job):
        sessions = worker.get_session()
        assert jobs.claim_next(next(sessions), start + jobs.LEASE + timedelta(seconds=1)) is not None
        sessions.close()
        return pipeline(job)

    jobs.run_once(db, slow, start)
    assert db.scalars(select(UsageEntry)).all() == []


def test_worker_processes_the_queue_and_stops(client, tenant, db):
    for i in range(2):
        submit(client, tenant, attempt=f"a{i}")
    stop = threading.Event()
    pipeline = AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback())
    done = []

    def counting(job):
        done.append(job.id)
        if len(done) == 2:
            stop.set()
        return pipeline(job)

    worker.run(counting, stop)
    assert len(db.scalars(select(UsageEntry)).all()) == 2
    assert {a.status for a in db.scalars(select(Assessment))} == {AssessmentStatus.DONE}


def test_word_positions_skip_insertions():
    from speaking_reviewer.pipeline import word_errors
    from speaking_reviewer.providers import AssessmentResult

    words = (WordResult("a", 90, "None"), WordResult("b", 10, "UnexpectedBreak"), WordResult("c", 10, "Omission"))
    result = AssessmentResult(1, 1, 1, "", words, 1, "fake", 0)
    assert [(e.word, i) for e, i, _ in word_errors("a b c", result)] == [("c", 2)]


def test_anthropic_attempt_fills_the_generic_columns_and_not_the_deepseek_ones(client, tenant, db):
    class Claude(FakeFeedback):
        def generate(self, data):
            return FeedbackResult(reply(), "anthropic", 1000, 50, 40, 35, "anthropic")

    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(FakeProvider(), get_storage(), Claude()))
    e = db.scalars(select(UsageEntry)).one()
    assert (e.feedback_provider, e.feedback_tokens_cached, e.feedback_tokens_in, e.feedback_tokens_out) == (
        "anthropic",
        1000,
        50,
        40,
    )
    assert (e.deepseek_tokens_cached, e.deepseek_tokens_uncached, e.deepseek_tokens_out) == (0, 0, 0)
    usage = client.get(f"/admin/tenants/{tenant['id']}/usage", headers={"X-Admin-Key": "test-admin-key"}).json()
    assert (usage["feedback_tokens_in"], usage["feedback_tokens_cached"], usage["feedback_tokens_out"]) == (
        50,
        1000,
        40,
    )

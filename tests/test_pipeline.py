import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from speaking_reviewer import jobs, ledger
from speaking_reviewer.feedback.models import FeedbackResult
from speaking_reviewer.models import Assessment, AssessmentStatus, Tenant, UsageEntry
from speaking_reviewer.pipeline import Pipeline
from speaking_reviewer.providers.base import (
    AssessmentResult,
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
    WordResult,
)
from speaking_reviewer.providers.stub import FakeProvider
from speaking_reviewer.storage import get_storage
from tests.providers.helpers import make_wav
from tests.test_assessments import submit


def fb_ok(data):
    return FeedbackResult("أحسنت! كمّل كده.", "deepseek", 100, 20, 60, 250)


@pytest.fixture
def job(client, tenant, db):
    # 500 ms silence + 1000 ms tone + 500 ms silence: trimmed to ~1.3 s with the 150 ms padding
    r = submit(client, tenant, audio=make_wav(), data={"reference_text": "the boy reads"})
    assert r.status_code == 202
    return db.get(Assessment, uuid.UUID(r.json()["id"]))


def pipeline(db, provider, feedback=fb_ok):
    return Pipeline(db=db, provider=provider, storage=get_storage(), feedback=feedback)


def entries(db):
    return db.scalars(select(UsageEntry)).all()


def test_success_charges_the_trimmed_duration_once_and_fills_the_contract(client, tenant, db, job):
    assert jobs.run_once(db, pipeline(db, FakeProvider(accuracy=80, fluency=70, completeness=90)))
    body = client.get(f"/v1/assessments/{job.id}", headers=tenant["headers"]).json()
    assert body["status"] == "done"
    assert body["scores"] == {"accuracy": 80.0, "fluency": 70.0, "completeness": 90.0, "overall": 80.0}
    assert body["evaluation"] == "أحسنت! كمّل كده." and body["transcript"] == "the boy reads"
    assert body["word_errors"] == []
    (e,) = entries(db)
    assert 1200 <= e.billed_ms <= 1400  # 2.0 s recording, billed after trimming the silence
    assert body["billed_seconds"] == round(e.billed_ms / 1000, 2)
    assert (e.deepseek_tokens_cached, e.deepseek_tokens_uncached, e.deepseek_tokens_out) == (100, 20, 60)
    assert e.cost_micro_usd == 250 and e.storage_bytes == job.audio_bytes and e.provider == "fake"


def test_word_errors_use_the_contract_shape(client, tenant, db, job):
    class Prov(FakeProvider):
        def assess(self, *a):
            r = super().assess(*a)
            words = (
                WordResult("the", 95, "None"),
                WordResult("boy", 40, "Mispronunciation"),
                WordResult("reads", 0, "Omission"),
            )
            return AssessmentResult(**{**r.__dict__, "words": words})

    jobs.run_once(db, pipeline(db, Prov()))
    body = client.get(f"/v1/assessments/{job.id}", headers=tenant["headers"]).json()
    assert body["word_errors"] == [
        {"word": "boy", "type": "mispronunciation", "index": 1},
        {"word": "reads", "type": "omission", "index": 2},
    ]


def test_rerunning_a_finished_attempt_never_charges_twice(db, job):
    jobs.run_once(db, pipeline(db, FakeProvider()))
    # simulate a crash after the charge but before the result was saved: the job is claimed and run again
    db.execute(update(Assessment).values(status=AssessmentStatus.QUEUED, result=None, next_run_at=datetime.now(UTC)))
    db.commit()
    assert jobs.run_once(db, pipeline(db, FakeProvider()))
    assert len(entries(db)) == 1


def test_transient_provider_failure_does_not_charge_and_stays_under_review(client, tenant, db, job):
    assert jobs.run_once(db, pipeline(db, FakeProvider(error=ProviderTransientError("503"))))
    assert entries(db) == []
    assert client.get(f"/v1/assessments/{job.id}", headers=tenant["headers"]).json()["status"] == "under_review"


def test_permanent_provider_failure_fails_without_charge(client, tenant, db, job):
    jobs.run_once(db, pipeline(db, FakeProvider(error=ProviderPermanentError("no speech"))))
    body = client.get(f"/v1/assessments/{job.id}", headers=tenant["headers"]).json()
    assert body["status"] == "failed" and "no speech" in body["error"] and entries(db) == []


def test_auth_failure_waits_without_consuming_runs(db, job):
    now = datetime.now(UTC)
    prov = FakeProvider(error=ProviderAuthError("401"))
    for _ in range(jobs.MAX_RUNS + 3):  # a key outage far longer than the normal retry budget
        now += jobs.AUTH_WAIT + timedelta(seconds=1)
        assert jobs.run_once(db, pipeline(db, prov), now)
        db.refresh(job)
        assert job.status == AssessmentStatus.QUEUED and job.runs == 0
    assert entries(db) == []
    now += jobs.AUTH_WAIT + timedelta(seconds=1)  # the key is fixed: the same job completes
    jobs.run_once(db, pipeline(db, FakeProvider()), now)
    db.refresh(job)
    assert job.status == AssessmentStatus.DONE and len(entries(db)) == 1


def test_corrupt_stored_audio_fails_permanently(db, job):
    get_storage().path(job.audio_path).write_bytes(b"not a wav")
    jobs.run_once(db, pipeline(db, FakeProvider()))
    db.refresh(job)
    assert job.status == AssessmentStatus.FAILED and "audio rejected" in job.error and entries(db) == []


def test_feedback_input_carries_no_identity(db, job):
    seen = []

    def spy(data):
        seen.append(data)
        return fb_ok(data)

    jobs.run_once(db, pipeline(db, FakeProvider(), spy))
    assert set(seen[0].__dataclass_fields__) == {
        "accuracy",
        "fluency",
        "completeness",
        "transcript",
        "reference_text",
        "word_errors",
        "phoneme_errors",
    }


def test_overrun_by_an_assessed_attempt_is_recorded_and_flagged(db, tenant, job):
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "earlier", 20 * 60_000 - 500)
    jobs.run_once(db, pipeline(db, FakeProvider()))
    mine = [e for e in entries(db) if e.idempotency_key == job.attempt_id]
    assert len(mine) == 1 and mine[0].over_limit
    assert ledger.standing(db, db.get(Tenant, uuid.UUID(tenant["id"])), "stu-1").student_remaining_ms == 0


def test_worker_main_drains_the_queue_and_stops(job, monkeypatch, db):
    from speaking_reviewer import worker

    monkeypatch.setattr("speaking_reviewer.worker.build_pipeline", lambda session: pipeline(session, FakeProvider()))
    monkeypatch.setattr(worker, "IDLE_SLEEP", 0)
    worker.main(max_idle_loops=2)
    db.expire_all()
    assert db.get(Assessment, job.id).status == AssessmentStatus.DONE

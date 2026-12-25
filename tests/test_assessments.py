import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from speaking_reviewer import jobs, ledger
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Assessment, AssessmentStatus, Tenant
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.providers.helpers import make_wav

MIN = 60_000
WAV = make_wav(lead_ms=0, tone_ms=20, trail_ms=0)


def outcome(result=None, billed_ms=1000):
    return jobs.Outcome(result or {}, billed_ms, ledger.Measurements())


def submit(client, tenant, attempt="att-1", student="stu-1", **over):
    data = {"student_ref": student, "attempt_id": attempt, "reference_text": "Hello world", **over.pop("data", {})}
    files = {"audio": ("a.wav", over.pop("audio", WAV), over.pop("ctype", "audio/wav"))}
    return client.post("/v1/assessments", data=data, files=files, headers=tenant["headers"])


def test_submit_stores_recording_and_queues(client, tenant, db):
    r = submit(client, tenant)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    job = db.get(Assessment, uuid.UUID(r.json()["id"]))
    assert job.audio_bytes == len(WAV) and len(job.audio_sha256) == 64 and job.audio_path.endswith(".wav")
    assert get_storage().read(job.audio_path) == WAV


def test_resubmitting_the_same_attempt_is_the_same_job(client, tenant, db):
    a = submit(client, tenant).json()
    b = submit(client, tenant, audio=WAV + b"other").json()
    assert a["id"] == b["id"]
    assert len(db.scalars(select(Assessment)).all()) == 1


def test_attempt_ids_are_per_tenant(client, tenant, db):
    other = client.post("/admin/tenants", json={"slug": "other", "name": "O"}, headers=ADMIN).json()
    k = client.post(f"/admin/tenants/{other['id']}/keys", json={}, headers=ADMIN).json()["key"]
    a = submit(client, tenant).json()
    r = client.post(
        "/v1/assessments",
        data={"student_ref": "s", "attempt_id": "att-1", "reference_text": "x"},
        files={"audio": ("a.wav", WAV, "audio/wav")},
        headers={"X-API-Key": k},
    )
    assert r.status_code == 202 and r.json()["id"] != a["id"]
    # and a tenant cannot read another tenant's assessment
    assert client.get(f"/v1/assessments/{a['id']}", headers={"X-API-Key": k}).status_code == 404
    assert client.get(f"/v1/assessments/{a['id']}", headers=tenant["headers"]).status_code == 200


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"ctype": "text/plain"}, 415),
        ({"ctype": "audio/webm"}, 415),
        ({"ctype": "audio/ogg"}, 415),
        ({"audio": b"OggS" + b"\x00" * 100}, 415),  # another container labelled as WAV
        ({"audio": b""}, 422),
        ({"data": {"criteria": "not json"}}, 422),
        ({"data": {"criteria": "[1]"}}, 422),
        ({"data": {"student_ref": "bad ref"}}, 422),
        ({"data": {"reference_text": ""}}, 422),
    ],
)
def test_submit_validation(client, tenant, kwargs, code):
    assert submit(client, tenant, **kwargs).status_code == code


def test_upload_size_cap(client, tenant, monkeypatch):
    monkeypatch.setenv("AISR_MAX_UPLOAD_BYTES", "50")
    from speaking_reviewer.config import get_settings

    get_settings.cache_clear()
    assert submit(client, tenant, audio=WAV[:51]).status_code == 413


def test_submit_requires_key(client):
    r = client.post("/v1/assessments", data={}, files={"audio": ("a.wav", WAV, "audio/wav")})
    assert r.status_code == 401


def test_preflight_blocks_new_attempts_when_student_out_of_time(client, tenant, db):
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "used", 20 * MIN)
    r = submit(client, tenant, attempt="new")
    assert r.status_code == 429 and r.json()["detail"] == "student_quota_exceeded"
    assert submit(client, tenant, attempt="other-student", student="stu-2").status_code == 202


def test_preflight_blocks_when_tenant_pool_is_used(client, tenant, db):
    client.patch(f"/admin/tenants/{tenant['id']}", json={"changed_by": "u-1", "pool_minutes": 5}, headers=ADMIN)
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "used", 5 * MIN)
    assert submit(client, tenant, student="stu-2").json()["detail"] == "tenant_quota_exceeded"


def test_an_already_submitted_attempt_is_returned_even_if_quota_is_now_gone(client, tenant, db):
    first = submit(client, tenant).json()
    ledger.charge(db, uuid.UUID(tenant["id"]), "stu-1", "used", 20 * MIN)
    assert submit(client, tenant).json()["id"] == first["id"]


# ---- queue -------------------------------------------------------------------------------------------------


@pytest.fixture
def queued(client, tenant, db):
    submit(client, tenant)
    return db.scalar(select(Assessment))


def test_run_once_completes_a_job(db, queued):
    assert jobs.run_once(db, lambda a: outcome({"score": 90}))
    db.refresh(queued)
    assert queued.status == AssessmentStatus.DONE and queued.result == {"score": 90} and queued.completed_at
    assert not jobs.run_once(db, lambda a: outcome())  # queue empty


def test_transient_error_retries_with_backoff_and_hides_the_error(client, tenant, db, queued):
    now = datetime.now(UTC)

    def boom(a):
        raise jobs.PipelineTransient("azure 503")

    assert jobs.run_once(db, boom, now)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.QUEUED and queued.runs == 1 and queued.next_run_at > now
    assert not jobs.run_once(db, boom, now)  # not due yet
    # the caller sees only "queued" (under review), not the provider error
    body = client.get(f"/v1/assessments/{queued.id}", headers=tenant["headers"]).json()
    assert body["status"] == "under_review" and body["error"] == ""
    assert jobs.run_once(db, lambda a: outcome({"ok": 1}), queued.next_run_at + timedelta(seconds=1))
    db.refresh(queued)
    assert queued.status == AssessmentStatus.DONE and queued.runs == 2


def test_gives_up_after_max_runs(db, queued):
    now = datetime.now(UTC)

    def boom(a):
        raise jobs.PipelineTransient("down")

    for _ in range(jobs.MAX_RUNS):
        now += timedelta(hours=1)
        assert jobs.run_once(db, boom, now)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.FAILED and queued.runs == jobs.MAX_RUNS and queued.error == "down"


def test_permanent_error_fails_at_once(db, queued):
    def bad(a):
        raise jobs.PipelinePermanent("not audio")

    jobs.run_once(db, bad)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.FAILED and queued.runs == 1


def test_unexpected_exception_is_retried_without_leaking_details(db, queued):
    def bug(a):
        raise KeyError("secret-looking detail")

    jobs.run_once(db, bug)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.QUEUED and queued.error == "KeyError"


def test_crashed_worker_job_is_reclaimed_after_the_lease(db, queued):
    now = datetime.now(UTC)
    assert jobs.claim_next(db, now) is not None  # worker takes it and dies
    assert jobs.claim_next(db, now + timedelta(minutes=1)) is None
    again = jobs.claim_next(db, now + jobs.LEASE + timedelta(seconds=1))
    assert again is not None and again.runs == 2


def test_failed_job_is_never_charged(db, tenant, queued):
    def bad(a):
        raise jobs.PipelinePermanent("x")

    jobs.run_once(db, bad)
    st = ledger.standing(db, db.get(Tenant, uuid.UUID(tenant["id"])), "stu-1")
    assert st.tenant_used_ms == 0


def test_two_workers_never_claim_the_same_job(db, queued):
    import threading

    got: list[bool] = []

    def worker():
        g = get_session()
        s = next(g)
        got.append(jobs.claim_next(s) is not None)
        g.close()

    ts = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got.count(True) == 1


def test_storage_rejects_path_escape(tmp_path):
    from speaking_reviewer.storage import AudioStorage

    st = AudioStorage(tmp_path)
    with pytest.raises(ValueError, match="escapes"):
        st.read("../../etc/passwd")


# ---- stale and dead workers --------------------------------------------------------------------------------


@pytest.fixture
def other_db():
    gen = get_session()
    yield next(gen)
    gen.close()


@pytest.mark.parametrize("late_error", [None, jobs.PipelineTransient("late"), jobs.PipelinePermanent("late")])
def test_a_reclaimed_worker_cannot_overwrite_the_new_run(db, other_db, queued, late_error):
    start = datetime.now(UTC)
    later = start + jobs.LEASE + timedelta(seconds=1)

    def slow(a):  # while this run hangs past its lease, a second worker reclaims the job and finishes it
        assert jobs.run_once(other_db, lambda b: outcome({"winner": True}), later)
        if late_error:
            raise late_error
        return outcome({"winner": False})

    assert jobs.run_once(db, slow, start)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.DONE and queued.result == {"winner": True}
    assert queued.runs == 2 and queued.error == ""


def test_a_stale_run_is_dropped_while_the_new_claim_is_still_processing(db, other_db, queued):
    start = datetime.now(UTC)

    def slow(a):
        assert jobs.claim_next(other_db, start + jobs.LEASE + timedelta(seconds=1)) is not None
        return outcome({"stale": True})

    assert jobs.run_once(db, slow, start)
    db.refresh(queued)
    assert queued.status == AssessmentStatus.PROCESSING and queued.result is None and queued.runs == 2


def test_a_job_that_keeps_killing_its_worker_fails_after_max_runs(client, tenant, db, queued):
    now = datetime.now(UTC)
    for _ in range(jobs.MAX_RUNS):  # every worker dies without reporting
        now += jobs.LEASE + timedelta(seconds=1)
        assert jobs.claim_next(db, now) is not None
    submit(client, tenant, attempt="next")
    now += jobs.LEASE + timedelta(seconds=1)
    following = jobs.claim_next(db, now)  # the dead job is closed and the next one is served in the same call
    assert following is not None and following.attempt_id == "next"
    db.refresh(queued)
    assert queued.status == AssessmentStatus.FAILED and queued.runs == jobs.MAX_RUNS and queued.completed_at


def test_status_is_under_review_once_a_run_has_started(client, tenant, db, queued):
    url = f"/v1/assessments/{queued.id}"
    assert client.get(url, headers=tenant["headers"]).json()["status"] == "queued"
    assert jobs.claim_next(db) is not None
    assert client.get(url, headers=tenant["headers"]).json()["status"] == "under_review"


# ---- body limit --------------------------------------------------------------------------------------------


def test_default_upload_cap_is_two_megabytes(client, tenant):
    assert submit(client, tenant, audio=WAV + b"\x00" * (2 * 1024 * 1024)).status_code == 413


@pytest.fixture
def no_form_parsing(monkeypatch):
    from starlette.requests import Request

    def parsed(*args, **kwargs):
        raise AssertionError("the body was parsed")

    monkeypatch.setattr(Request, "form", parsed)


def test_declared_oversize_body_is_refused_before_parsing(client, tenant, no_form_parsing):
    r = submit(client, tenant, audio=b"x" * (3 * 1024 * 1024))
    assert r.status_code == 413 and r.json()["detail"] == "request body too large"


def test_body_without_a_length_is_cut_off_at_the_limit(client, tenant):
    head = b'--b\r\nContent-Disposition: form-data; name="audio"; filename="a.wav"\r\n\r\n'
    chunks = iter([head, *[b"x" * 1024 * 1024] * 3, b"\r\n--b--\r\n"])
    headers = {**tenant["headers"], "Content-Type": "multipart/form-data; boundary=b"}
    r = client.post("/v1/assessments", content=chunks, headers=headers)
    assert r.status_code == 413


# ---- in-flight reservation ---------------------------------------------------------------------------------


def test_queued_attempts_reserve_student_time(client, tenant, db):
    client.put("/v1/students/stu-1/limit", json={"minutes": 1}, headers=tenant["headers"])
    assert [submit(client, tenant, attempt=f"a{i}").status_code for i in range(4)] == [202, 202, 429, 429]
    assert submit(client, tenant, attempt="a0").status_code == 202  # an accepted attempt is never refused
    assert jobs.run_once(db, lambda a: outcome(billed_ms=1))  # finished: the reservation gives way to the real charge
    assert submit(client, tenant, attempt="a9").status_code == 202


def test_processing_attempts_reserve_the_tenant_pool(client, tenant, db):
    client.patch(f"/admin/tenants/{tenant['id']}", json={"changed_by": "u-1", "pool_minutes": 1}, headers=ADMIN)
    for i in range(2):
        assert submit(client, tenant, attempt=f"a{i}", student=f"s{i}").status_code == 202
        assert jobs.claim_next(db) is not None
    assert submit(client, tenant, attempt="a2", student="s2").json()["detail"] == "tenant_quota_exceeded"


def test_a_simultaneous_burst_cannot_pass_the_limit(client, tenant, db):
    from concurrent.futures import ThreadPoolExecutor

    client.put("/v1/students/stu-1/limit", json={"minutes": 1}, headers=tenant["headers"])
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda i: submit(client, tenant, attempt=f"b{i}").status_code, range(8)))
    assert sorted(codes) == [202, 202] + [429] * 6
    assert len(db.scalars(select(Assessment)).all()) == 2


def test_the_same_attempt_sent_simultaneously_is_one_job(client, tenant, db):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(6) as pool:
        replies = list(pool.map(lambda _: submit(client, tenant).json(), range(6)))
    assert len({r["id"] for r in replies}) == 1
    assert len(db.scalars(select(Assessment)).all()) == 1


@pytest.mark.parametrize("reference", [" ", "...", "؟", "«»"])
def test_a_reference_without_a_word_is_refused(client, tenant, reference):
    data = {"student_ref": "s", "attempt_id": "a", "reference_text": reference}
    r = client.post(
        "/v1/assessments", data=data, files={"audio": ("a.wav", b"x", "audio/wav")}, headers=tenant["headers"]
    )
    assert (r.status_code, r.json()["detail"]) == (422, "reference_text has no words")

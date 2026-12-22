import json
import logging
import uuid

from sqlalchemy import select

from speaking_reviewer import ledger
from speaking_reviewer.models import Assessment, StudentExtra, Tenant
from speaking_reviewer.openapi_export import TARGET, tenant_openapi
from tests.conftest import ADMIN
from tests.test_assessments import WAV, submit

MIN = 60_000


def other_tenant(client):
    other = client.post("/admin/tenants", json={"slug": "other", "name": "O"}, headers=ADMIN).json()
    key = client.post(f"/admin/tenants/{other['id']}/keys", json={}, headers=ADMIN).json()["key"]
    return {"id": other["id"], "headers": {"X-API-Key": key}}


def charge(db, tenant, student, ms, key):
    ledger.charge(db, uuid.UUID(tenant["id"]), student, key, ms)


def test_recording_is_streamed_to_its_tenant_and_logged(client, tenant, caplog):
    job = submit(client, tenant).json()["id"]
    with caplog.at_level(logging.INFO, logger="speaking_reviewer.audit"):
        r = client.get(f"/v1/assessments/{job}/audio", headers=tenant["headers"])
    assert r.status_code == 200 and r.content == WAV
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["cache-control"] == "private, no-store"
    assert f"tenant={tenant['id']} assessment={job} outcome=served" in caplog.text


def test_recording_is_not_visible_to_others(client, tenant, caplog):
    job = submit(client, tenant).json()["id"]
    other = other_tenant(client)
    with caplog.at_level(logging.INFO, logger="speaking_reviewer.audit"):
        r = client.get(f"/v1/assessments/{job}/audio", headers=other["headers"])
    assert r.status_code == 404 and WAV not in r.content
    assert f"tenant={other['id']} assessment={job} outcome=not_found" in caplog.text
    assert client.get(f"/v1/assessments/{job}/audio").status_code == 401
    assert client.get(f"/v1/assessments/{uuid.uuid4()}/audio", headers=tenant["headers"]).status_code == 404
    assert client.get("/v1/assessments/..%2F..%2Fetc/audio", headers=tenant["headers"]).status_code in (404, 422)


def test_recording_path_cannot_leave_the_tenant_directory(client, tenant, db):
    job_id = uuid.UUID(submit(client, tenant).json()["id"])
    other = other_tenant(client)
    theirs = submit(client, other).json()["id"]
    other_path = db.get(Assessment, uuid.UUID(theirs)).audio_path
    job = db.get(Assessment, job_id)
    # Even if a stored path were wrong, neither another tenant's file nor a file outside the root is served.
    for bad in (other_path, f"{tenant['id']}/../{other_path}", "../../etc/hosts", "/etc/hosts", f"{tenant['id']}/gone"):
        job.audio_path = bad
        db.commit()
        assert client.get(f"/v1/assessments/{job_id}/audio", headers=tenant["headers"]).status_code == 404, bad


def test_teacher_sets_the_default_allowance(client, tenant):
    h = tenant["headers"]
    client.put("/v1/students/own/limit", json={"minutes": 7}, headers=h)
    r = client.put("/v1/default-student-limit", json={"minutes": 10}, headers=h)
    assert r.json() == {"minutes": 10, "default_student_ms": 10 * MIN}
    assert client.get("/v1/default-student-limit", headers=h).json() == r.json()
    assert client.get("/v1/students/stu-1/quota", headers=h).json()["student_limit_ms"] == 10 * MIN
    assert client.get("/v1/students/own/quota", headers=h).json()["student_limit_ms"] == 7 * MIN
    assert client.put("/v1/default-student-limit", json={"minutes": 0}, headers=h).status_code == 422


def test_student_extra_is_set_not_added_and_lasts_one_cycle(client, tenant, db):
    h = tenant["headers"]
    for _ in range(2):
        r = client.put("/v1/students/stu-1/extra-minutes", json={"minutes": 5}, headers=h)
    assert r.json()["student_limit_ms"] == 25 * MIN and r.json()["student_extra_ms"] == 5 * MIN
    row = db.scalars(select(StudentExtra)).one()
    later = row.cycle_start.replace(year=row.cycle_start.year + 1)
    st = ledger.standing(db, db.get(Tenant, uuid.UUID(tenant["id"])), "stu-1", today=later)
    assert st.student_limit_ms == 20 * MIN and st.student_extra_ms == 0
    r = client.put("/v1/students/stu-1/extra-minutes", json={"minutes": 0}, headers=h)
    assert r.json()["student_limit_ms"] == 20 * MIN
    assert client.put("/v1/students/stu-1/extra-minutes", json={"minutes": -1}, headers=h).status_code == 422


def test_teacher_cannot_raise_the_tenant_pool(client, tenant, db):
    h = tenant["headers"]
    client.put("/v1/default-student-limit", json={"minutes": 5000}, headers=h)
    client.put("/v1/students/stu-1/limit", json={"minutes": 5000}, headers=h)
    client.put("/v1/students/stu-1/extra-minutes", json={"minutes": 5000}, headers=h)
    assert client.get("/v1/quota", headers=h).json()["tenant_limit_ms"] == 100 * MIN
    charge(db, tenant, "stu-2", 100 * MIN, "all-of-it")
    r = submit(client, tenant)
    assert r.status_code == 429 and r.json()["detail"] == "tenant_quota_exceeded"


def test_extra_minutes_unblock_a_student(client, tenant, db):
    charge(db, tenant, "stu-1", 20 * MIN, "used-up")
    assert submit(client, tenant).json()["detail"] == "student_quota_exceeded"
    client.put("/v1/students/stu-1/extra-minutes", json={"minutes": 1}, headers=tenant["headers"])
    assert submit(client, tenant).status_code == 202


def test_bulk_quota(client, tenant, db):
    h = tenant["headers"]
    client.put("/v1/students/u2/limit", json={"minutes": 30}, headers=h)
    client.put("/v1/students/u1/extra-minutes", json={"minutes": 2}, headers=h)
    charge(db, tenant, "u1", 3 * MIN, "a")
    r = client.get("/v1/students/quota?refs=u1,u2,u3,u1", headers=h)
    body = r.json()
    assert r.status_code == 200 and body["tenant_used_ms"] == 3 * MIN
    assert [x["student_ref"] for x in body["results"]] == ["u1", "u2", "u3"]
    for row in body["results"]:  # the same numbers as the single-student call
        one = client.get(f"/v1/students/{row['student_ref']}/quota", headers=h).json()
        assert all(one[k] == v for k, v in row.items() if k != "student_ref")
    theirs = client.get("/v1/students/quota?refs=u1", headers=other_tenant(client)["headers"]).json()
    assert theirs["results"][0]["student_used_ms"] == 0 and theirs["results"][0]["student_extra_ms"] == 0


def test_bulk_quota_is_bounded(client, tenant):
    h = tenant["headers"]
    ok = ",".join(f"u{i}" for i in range(200))
    assert len(client.get(f"/v1/students/quota?refs={ok}", headers=h).json()["results"]) == 200
    for bad in (f"{ok},u200", "", "u1,", "u1,bad ref", "x" * 129):
        assert client.get("/v1/students/quota", params={"refs": bad}, headers=h).status_code == 422, bad


def test_openapi_file_is_current():
    assert json.loads(TARGET.read_text(encoding="utf-8")) == tenant_openapi(), (
        "docs/openapi.json is stale: run PYTHONPATH=src python -m speaking_reviewer.openapi_export"
    )


def test_openapi_covers_the_tenant_api_only():
    schema = tenant_openapi()
    assert "/v1/assessments/{assessment_id}/audio" in schema["paths"]
    assert all(path.startswith("/v1/") for path in schema["paths"])
    assert "x-api-key" not in json.dumps(schema["paths"]).lower()

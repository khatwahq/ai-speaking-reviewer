import json
import logging
import uuid
from pathlib import Path

from speaking_reviewer import ledger
from speaking_reviewer.main import app
from tests.conftest import ADMIN
from tests.providers.helpers import make_wav
from tests.test_assessments import submit

MIN = 60_000


def test_header_name_is_case_insensitive(client, tenant):
    assert client.get("/v1/quota", headers={"X-Api-Key": tenant["key"]}).status_code == 200


def test_submit_refuses_wrong_sample_rate_or_channels_up_front(client, tenant, db):
    for wav in (make_wav(rate=44100), make_wav(channels=2)):
        r = submit(client, tenant, audio=wav)
        assert r.status_code == 415 and "16 kHz mono" in r.json()["detail"]
    r = submit(client, tenant, audio=make_wav(lead_ms=0, tone_ms=40000, trail_ms=0))
    assert r.status_code == 422
    from sqlalchemy import select

    from speaking_reviewer.models import Assessment

    assert db.scalars(select(Assessment)).all() == []  # nothing stored, no quota held


def test_result_fields_are_null_until_done(client, tenant):
    body = submit(client, tenant).json()
    assert body["status"] == "queued"
    assert all(body[k] is None for k in ("scores", "word_errors", "evaluation", "transcript", "billed_seconds"))


def test_audio_download_is_tenant_scoped_and_logged(client, tenant, caplog):
    wav = make_wav()
    aid = submit(client, tenant, audio=wav).json()["id"]
    with caplog.at_level(logging.INFO, logger="speaking_reviewer.audio_access"):
        r = client.get(f"/v1/assessments/{aid}/audio", headers=tenant["headers"])
    assert r.status_code == 200 and r.content == wav and r.headers["content-type"] == "audio/wav"
    assert "no-store" in r.headers["cache-control"]
    assert any(aid in m for m in caplog.messages)
    other = client.post("/admin/tenants", json={"slug": "other", "name": "O"}, headers=ADMIN).json()
    k = client.post(f"/admin/tenants/{other['id']}/keys", json={}, headers=ADMIN).json()["key"]
    assert client.get(f"/v1/assessments/{aid}/audio", headers={"X-Api-Key": k}).status_code == 404
    assert client.get(f"/v1/assessments/{aid}/audio").status_code == 401
    assert client.get(f"/v1/assessments/{uuid.uuid4()}/audio", headers=tenant["headers"]).status_code == 404


def test_packs_default_then_admin_override(client, tenant):
    default = client.get("/v1/packs", headers=tenant["headers"]).json()
    assert default == [{"minutes": 1000, "price_usd_cents": 3000}, {"minutes": 5000, "price_usd_cents": 15000}]
    put = client.put(
        f"/admin/tenants/{tenant['id']}/packs",
        json={"packs": [{"minutes": 2000, "price_usd_cents": 5000}, {"minutes": 500, "price_usd_cents": 1800}]},
        headers=ADMIN,
    )
    assert put.status_code == 200
    assert client.get("/v1/packs", headers=tenant["headers"]).json() == [
        {"minutes": 500, "price_usd_cents": 1800},
        {"minutes": 2000, "price_usd_cents": 5000},
    ]
    dup = {"packs": [{"minutes": 5, "price_usd_cents": 1}, {"minutes": 5, "price_usd_cents": 2}]}
    assert client.put(f"/admin/tenants/{tenant['id']}/packs", json=dup, headers=ADMIN).status_code == 422
    client.put(f"/admin/tenants/{tenant['id']}/packs", json={"packs": []}, headers=ADMIN)
    assert len(client.get("/v1/packs", headers=tenant["headers"]).json()) == 2  # back to the defaults


def test_packs_need_the_admin_key_to_change(client, tenant):
    assert client.put(f"/admin/tenants/{tenant['id']}/packs", json={"packs": []}).status_code == 401
    assert client.put("/v1/packs", json={"packs": []}, headers=tenant["headers"]).status_code == 405


def test_teacher_sets_default_allowance(client, tenant):
    assert client.put("/v1/default-allowance", json={"minutes": 10}, headers=tenant["headers"]).status_code == 200
    q = client.get("/v1/students/new-kid/quota", headers=tenant["headers"]).json()
    assert q["student_limit_ms"] == 10 * MIN
    client.put("/v1/students/vip/limit", json={"minutes": 40}, headers=tenant["headers"])  # an override is untouched
    client.put("/v1/default-allowance", json={"minutes": 5}, headers=tenant["headers"])
    assert client.get("/v1/students/vip/quota", headers=tenant["headers"]).json()["student_limit_ms"] == 40 * MIN
    assert client.put("/v1/default-allowance", json={"minutes": 0}, headers=tenant["headers"]).status_code == 422


def test_student_extra_minutes_add_to_the_current_limit(client, tenant):
    h = tenant["headers"]
    assert client.post("/v1/students/s1/extra", json={"minutes": 5}, headers=h).json()["student_limit_ms"] == 25 * MIN
    assert client.post("/v1/students/s1/extra", json={"minutes": 5}, headers=h).json()["student_limit_ms"] == 30 * MIN
    assert client.get("/v1/students/s2/quota", headers=h).json()["student_limit_ms"] == 20 * MIN


def test_bulk_quota(client, tenant, db):
    h = tenant["headers"]
    ledger.charge(db, uuid.UUID(tenant["id"]), "a", "k1", 3 * MIN)
    ledger.charge(db, uuid.UUID(tenant["id"]), "b", "k2", 7 * MIN)
    client.put("/v1/students/b/limit", json={"minutes": 8}, headers=h)
    r = client.post("/v1/students/quota", json={"student_refs": ["a", "b", "c", "a"]}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["tenant_used_ms"] == 10 * MIN
    got = {s["student_ref"]: s for s in body["students"]}
    assert list(got) == ["a", "b", "c"]  # duplicates collapse, order kept
    assert (got["a"]["student_used_ms"], got["a"]["student_remaining_ms"]) == (3 * MIN, 17 * MIN)
    assert (got["b"]["student_limit_ms"], got["b"]["student_remaining_ms"]) == (8 * MIN, 1 * MIN)
    assert (got["c"]["student_used_ms"], got["c"]["student_limit_ms"]) == (0, 20 * MIN)
    assert client.post("/v1/students/quota", json={"student_refs": []}, headers=h).status_code == 422
    assert client.post("/v1/students/quota", json={"student_refs": ["x"] * 1001}, headers=h).status_code == 422


def test_bulk_quota_is_tenant_scoped(client, tenant, db):
    other = client.post("/admin/tenants", json={"slug": "other", "name": "O"}, headers=ADMIN).json()
    k = client.post(f"/admin/tenants/{other['id']}/keys", json={}, headers=ADMIN).json()["key"]
    ledger.charge(db, uuid.UUID(tenant["id"]), "a", "k1", 3 * MIN)
    r = client.post("/v1/students/quota", json={"student_refs": ["a"]}, headers={"X-Api-Key": k}).json()
    assert r["students"][0]["student_used_ms"] == 0


def test_committed_openapi_document_is_current():
    committed = Path(__file__).parent.parent / "docs" / "openapi.json"
    current = json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert committed.read_text() == current, "run: python scripts/export_openapi.py"

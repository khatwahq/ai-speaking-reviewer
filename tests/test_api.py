from sqlalchemy import select

from tests.conftest import ADMIN

MIN = 60_000


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_admin_requires_key(client):
    assert client.get("/admin/tenants").status_code == 401
    assert client.get("/admin/tenants", headers={"X-Admin-Key": "nope"}).status_code == 401
    assert client.get("/admin/tenants", headers=ADMIN).status_code == 200


def test_tenant_defaults_and_validation(client):
    r = client.post("/admin/tenants", json={"slug": "def", "name": "D"}, headers=ADMIN)
    assert r.status_code == 201
    body = r.json()
    assert body["pool_ms"] == 20_000 * MIN and body["default_student_ms"] == 20 * MIN and body["cycle_day"] == 1
    assert client.post("/admin/tenants", json={"slug": "def", "name": "D"}, headers=ADMIN).status_code == 409
    assert client.post("/admin/tenants", json={"slug": "Bad Slug", "name": "D"}, headers=ADMIN).status_code == 422
    assert (
        client.post("/admin/tenants", json={"slug": "ok", "name": "D", "cycle_day": 32}, headers=ADMIN).status_code
        == 422
    )


def test_update_tenant_and_suspend(client, tenant):
    r = client.patch(
        f"/admin/tenants/{tenant['id']}",
        json={"changed_by": "u-1", "cycle_day": 15, "status": "suspended"},
        headers=ADMIN,
    )
    assert r.json()["cycle_day"] == 15 and r.json()["status"] == "suspended"
    assert client.get("/v1/quota", headers=tenant["headers"]).status_code == 403


def test_api_key_stored_hashed_and_revocable(client, tenant, db):
    from speaking_reviewer.models import ApiKey

    rows = db.scalars(select(ApiKey)).all()
    assert len(rows) == 1 and tenant["key"] not in (rows[0].key_hash, rows[0].prefix)
    assert tenant["key"].startswith("aisr_") and rows[0].key_hash != tenant["key"]
    assert client.get("/v1/quota", headers=tenant["headers"]).status_code == 200
    listing = client.get(f"/admin/tenants/{tenant['id']}/keys", headers=ADMIN).json()
    assert "key" not in listing[0] and "key_hash" not in listing[0]
    key_id = listing[0]["id"]
    assert client.delete(f"/admin/tenants/{tenant['id']}/keys/{key_id}", headers=ADMIN).json()["revoked_at"]
    assert client.get("/v1/quota", headers=tenant["headers"]).status_code == 401


def test_tenant_api_rejects_missing_or_wrong_key(client, tenant):
    assert client.get("/v1/quota").status_code == 401
    assert client.get("/v1/quota", headers={"X-API-Key": "aisr_wrong"}).status_code == 401


def test_quota_and_student_limit(client, tenant):
    q = client.get("/v1/quota", headers=tenant["headers"]).json()
    assert q["tenant_limit_ms"] == 100 * MIN and q["tenant_remaining_ms"] == 100 * MIN
    r = client.put("/v1/students/stu-1/limit", json={"minutes": 35}, headers=tenant["headers"])
    assert r.json()["student_limit_ms"] == 35 * MIN
    assert client.get("/v1/students/stu-2/quota", headers=tenant["headers"]).json()["student_limit_ms"] == 20 * MIN
    assert client.put("/v1/students/bad ref/limit", json={"minutes": 5}, headers=tenant["headers"]).status_code == 422


def test_tenants_are_isolated(client, tenant):
    other = client.post("/admin/tenants", json={"slug": "other", "name": "O"}, headers=ADMIN).json()
    k = client.post(f"/admin/tenants/{other['id']}/keys", json={}, headers=ADMIN).json()["key"]
    client.put("/v1/students/stu-1/limit", json={"minutes": 99}, headers=tenant["headers"])
    assert client.get("/v1/students/stu-1/quota", headers={"X-API-Key": k}).json()["student_limit_ms"] == 20 * MIN
    assert client.get(f"/admin/tenants/{tenant['id']}/keys/x", headers=ADMIN).status_code in (404, 405)


def test_extra_minutes_flow_pending_then_approved(client, tenant):
    r = client.post("/v1/extra-requests", json={"minutes": 1000, "note": "exam week"}, headers=tenant["headers"])
    assert r.status_code == 201 and r.json()["status"] == "pending"
    rid = r.json()["id"]
    # pending changes nothing
    assert client.get("/v1/quota", headers=tenant["headers"]).json()["tenant_limit_ms"] == 100 * MIN
    assert [x["id"] for x in client.get("/admin/extra-requests?status=pending", headers=ADMIN).json()] == [rid]
    assert client.post(f"/admin/extra-requests/{rid}/approve", headers=ADMIN).json()["status"] == "approved"
    assert client.get("/v1/quota", headers=tenant["headers"]).json()["tenant_limit_ms"] == 1100 * MIN
    assert client.post(f"/admin/extra-requests/{rid}/reject", headers=ADMIN).status_code == 409


def test_rejected_request_adds_nothing(client, tenant):
    rid = client.post("/v1/extra-requests", json={"minutes": 5000}, headers=tenant["headers"]).json()["id"]
    assert client.post(f"/admin/extra-requests/{rid}/reject", headers=ADMIN).json()["status"] == "rejected"
    assert client.get("/v1/quota", headers=tenant["headers"]).json()["tenant_limit_ms"] == 100 * MIN


def test_usage_summary(client, tenant, db):
    import uuid

    from speaking_reviewer import ledger

    ledger.charge(db, uuid.UUID(tenant["id"]), "s1", "a", 7000, ledger.Measurements("azure", 1, 2, 3, 400, 500))
    u = client.get(f"/admin/tenants/{tenant['id']}/usage", headers=ADMIN).json()
    assert (u["attempts"], u["billed_ms"], u["deepseek_tokens_out"], u["cost_micro_usd"], u["storage_bytes"]) == (
        1,
        7000,
        3,
        400,
        500,
    )


def test_last_used_written_at_most_once_a_minute(client, tenant, db):
    from speaking_reviewer.models import ApiKey

    client.get("/v1/quota", headers=tenant["headers"])
    first = db.scalar(select(ApiKey)).last_used_at
    assert first is not None
    client.get("/v1/quota", headers=tenant["headers"])
    db.expire_all()
    assert db.scalar(select(ApiKey)).last_used_at == first  # second call within a minute: no write

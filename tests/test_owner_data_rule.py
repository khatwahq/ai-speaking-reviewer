"""Owner's rule: usage is never edited or deleted, and every change of a tenant's settings keeps who made it."""

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from speaking_reviewer import ledger
from speaking_reviewer.models import TenantSettingChange, UsageEntry
from tests.conftest import ADMIN

MIN = 60_000


def _patch(client, tenant, **body):
    return client.patch(f"/admin/tenants/{tenant['id']}", json=body, headers=ADMIN)


def _history(db):
    rows = db.scalars(select(TenantSettingChange).order_by(TenantSettingChange.created_at)).all()
    return {(c.setting, c.old_value, c.new_value, c.changed_by) for c in rows}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE usage_ledger SET billed_ms = 1",
        "UPDATE usage_ledger SET billed_ms = 1 WHERE false",
        "DELETE FROM usage_ledger",
        "TRUNCATE usage_ledger",
        "TRUNCATE tenants CASCADE",
    ],
)
def test_the_database_refuses_to_rewrite_usage(tenant, db, statement):
    ledger.charge(db, uuid.UUID(tenant["id"]), "s1", "a", 7000)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(statement))
    db.rollback()
    assert [e.billed_ms for e in db.scalars(select(UsageEntry))] == [7000]
    assert ledger.charge(db, uuid.UUID(tenant["id"]), "s1", "b", 8000)[1] is True  # new charges still work


def test_every_changed_field_is_kept(client, tenant, db):
    r = _patch(
        client,
        tenant,
        name="Acme 2",
        status="suspended",
        cycle_day=15,
        pool_minutes=200,
        default_student_minutes=30,
        prosody_enabled=True,
        changed_by="u-7",
    )
    assert r.status_code == 200 and (r.json()["pool_ms"], r.json()["status"]) == (200 * MIN, "suspended")
    assert _history(db) == {
        ("name", "Acme", "Acme 2", "u-7"),
        ("status", "active", "suspended", "u-7"),
        ("cycle_day", "1", "15", "u-7"),
        ("pool_ms", str(100 * MIN), str(200 * MIN), "u-7"),
        ("default_student_ms", str(20 * MIN), str(30 * MIN), "u-7"),
        ("prosody_enabled", "false", "true", "u-7"),
    }


def test_only_real_changes_are_kept(client, tenant, db):
    assert _patch(client, tenant, name="Acme", pool_minutes=100, cycle_day=2, changed_by="u-7").status_code == 200
    assert _history(db) == {("cycle_day", "1", "2", "u-7")}


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x"},
        {"status": "suspended"},
        {"cycle_day": 2},
        {"pool_minutes": 5},
        {"default_student_minutes": 5},
        {"pool_minutes": 5, "changed_by": " "},
        {"pool_minutes": 5, "changed_by": None},
    ],
)
def test_a_change_without_a_name_is_refused_and_changes_nothing(client, tenant, db, body):
    before = client.get(f"/admin/tenants/{tenant['id']}", headers=ADMIN).json()
    assert _patch(client, tenant, **body).status_code == 422
    assert client.get(f"/admin/tenants/{tenant['id']}", headers=ADMIN).json() == before and _history(db) == set()


def test_a_default_changed_by_the_client_itself_is_kept_too(client, tenant, db):
    for _ in range(2):  # the repeat records nothing
        r = client.put("/v1/default-student-limit", json={"minutes": 10}, headers=tenant["headers"])
        assert r.json()["minutes"] == 10
    assert _history(db) == {("default_student_ms", str(20 * MIN), str(10 * MIN), "tenant-api")}

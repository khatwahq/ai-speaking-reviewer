import threading
import uuid
from datetime import date

import pytest

from speaking_reviewer import ledger
from speaking_reviewer.db import get_session
from speaking_reviewer.ledger import Measurements
from speaking_reviewer.models import ExtraRequest, ExtraStatus, Tenant, TenantStatus

MIN = 60_000
TODAY = date(2026, 12, 22)


def tid(t):
    return uuid.UUID(t["id"])


def test_charge_is_idempotent(db, tenant):
    e1, created1 = ledger.charge(db, tid(tenant), "s1", "attempt-1", 10_000, today=TODAY)
    e2, created2 = ledger.charge(db, tid(tenant), "s1", "attempt-1", 10_000, today=TODAY)
    assert created1 and not created2 and e1.id == e2.id
    t = db.get(Tenant, tid(tenant))
    assert ledger.standing(db, t, "s1", TODAY).student_used_ms == 10_000


def test_repeat_key_is_not_charged_even_when_quota_is_exhausted(db, tenant):
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=TODAY)  # exactly the student limit
    again, created = ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=TODAY)
    assert not created and again.billed_ms == 20 * MIN


def test_student_limit_is_hard(db, tenant):
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN - 1000, today=TODAY)
    with pytest.raises(ledger.StudentQuotaExceeded):
        ledger.charge(db, tid(tenant), "s1", "b", 2000, today=TODAY)
    ledger.charge(db, tid(tenant), "s1", "c", 1000, today=TODAY)  # exactly at the limit is allowed
    ledger.charge(db, tid(tenant), "s2", "d", 5000, today=TODAY)  # other students unaffected


def test_tenant_pool_is_hard(db, client, tenant):
    client.patch(f"/admin/tenants/{tenant['id']}", json={"pool_minutes": 30}, headers={"X-Admin-Key": "test-admin-key"})
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=TODAY)
    with pytest.raises(ledger.TenantQuotaExceeded):
        ledger.charge(db, tid(tenant), "s2", "b", 11 * MIN, today=TODAY)


def test_new_cycle_resets_usage(db, tenant):
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=date(2026, 12, 22))
    # tenant cycle day is 1, so 1 Jan opens a new cycle
    ledger.charge(db, tid(tenant), "s1", "b", 5 * MIN, today=date(2027, 1, 1))


def test_suspended_tenant_cannot_charge(db, tenant):
    t = db.get(Tenant, tid(tenant))
    t.status = TenantStatus.SUSPENDED
    db.commit()
    with pytest.raises(ledger.TenantSuspended):
        ledger.charge(db, tid(tenant), "s1", "a", 1000, today=TODAY)


def test_approved_extra_minutes_raise_pool_for_the_cycle_only(db, tenant):
    t = db.get(Tenant, tid(tenant))
    db.add(ExtraRequest(tenant_id=t.id, ms=50 * MIN, status=ExtraStatus.APPROVED, cycle_start=date(2026, 12, 1)))
    db.add(ExtraRequest(tenant_id=t.id, ms=999 * MIN, status=ExtraStatus.PENDING))
    db.add(ExtraRequest(tenant_id=t.id, ms=999 * MIN, status=ExtraStatus.APPROVED, cycle_start=date(2026, 11, 1)))
    db.commit()
    assert ledger.standing(db, t, today=TODAY).tenant_limit_ms == 150 * MIN


def test_measurements_are_recorded(db, tenant):
    m = Measurements("azure", 100, 50, 200, 4_500, 12_345)
    e, _ = ledger.charge(db, tid(tenant), "s1", "a", 8000, m, today=TODAY)
    assert (e.provider, e.deepseek_tokens_cached, e.deepseek_tokens_out, e.cost_micro_usd, e.storage_bytes) == (
        "azure",
        100,
        200,
        4_500,
        12_345,
    )


def test_non_positive_charge_rejected(db, tenant):
    with pytest.raises(ValueError, match="positive"):
        ledger.charge(db, tid(tenant), "s1", "a", 0, today=TODAY)


def test_concurrent_charges_never_overrun_the_limit_or_double_charge(tenant):
    """10 threads race on a 20-minute limit: only 4 of 6 distinct 5-minute attempts fit; repeated keys count once."""
    results: list[str] = []

    def worker(key: str):
        gen = get_session()
        s = next(gen)
        try:
            _, created = ledger.charge(s, tid(tenant), "s1", key, 5 * MIN, today=TODAY)
            results.append("new" if created else "dup")
        except ledger.StudentQuotaExceeded:
            results.append("full")
        finally:
            gen.close()

    keys = [f"k{i}" for i in range(6)] + ["k0", "k1", "k2", "k3"]
    threads = [threading.Thread(target=worker, args=(k,)) for k in keys]
    [t.start() for t in threads]
    [t.join() for t in threads]
    gen = get_session()
    s = next(gen)
    used = ledger.standing(s, s.get(Tenant, tid(tenant)), "s1", TODAY).student_used_ms
    gen.close()
    assert used <= 20 * MIN
    assert used == results.count("new") * 5 * MIN

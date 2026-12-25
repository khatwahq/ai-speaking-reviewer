import threading
import uuid
from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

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


def test_check_blocks_new_attempts_at_student_limit(db, tenant):
    t = db.get(Tenant, tid(tenant))
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN - 1000, today=TODAY)
    with pytest.raises(ledger.StudentQuotaExceeded):
        ledger.check(db, t, "s1", 2000, today=TODAY)
    ledger.check(db, t, "s1", 1000, today=TODAY)  # exactly at the limit is allowed
    ledger.check(db, t, "s2", 5000, today=TODAY)  # other students unaffected


def test_check_blocks_new_attempts_at_tenant_pool(db, client, tenant):
    client.patch(
        f"/admin/tenants/{tenant['id']}",
        json={"changed_by": "u-1", "pool_minutes": 30},
        headers={"X-Admin-Key": "test-admin-key"},
    )
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=TODAY)
    with pytest.raises(ledger.TenantQuotaExceeded):
        ledger.check(db, db.get(Tenant, tid(tenant)), "s2", 11 * MIN, today=TODAY)


def test_assessed_attempt_is_charged_past_the_limit_and_flagged(db, tenant):
    e1, _ = ledger.charge(db, tid(tenant), "s1", "a", 15 * MIN, today=TODAY)
    e2, created = ledger.charge(db, tid(tenant), "s1", "b", 10 * MIN, today=TODAY)  # 25 > 20: student limit crossed
    assert created and not e1.over_limit and e2.over_limit
    with pytest.raises(ledger.StudentQuotaExceeded):  # the next NEW attempt is blocked
        ledger.check(db, db.get(Tenant, tid(tenant)), "s1", 1000, today=TODAY)


def test_tenant_pool_overrun_is_flagged(db, client, tenant):
    client.patch(
        f"/admin/tenants/{tenant['id']}",
        json={"changed_by": "u-1", "pool_minutes": 30},
        headers={"X-Admin-Key": "test-admin-key"},
    )
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=TODAY)
    e, _ = ledger.charge(db, tid(tenant), "s2", "b", 15 * MIN, today=TODAY)
    assert e.over_limit


def test_new_cycle_resets_usage(db, tenant):
    ledger.charge(db, tid(tenant), "s1", "a", 20 * MIN, today=date(2026, 12, 22))
    # tenant cycle day is 1, so 1 Jan opens a new cycle
    e, _ = ledger.charge(db, tid(tenant), "s1", "b", 5 * MIN, today=date(2027, 1, 1))
    assert not e.over_limit


def test_suspended_tenant_blocked_at_preflight_but_assessed_attempt_still_charged(db, tenant):
    t = db.get(Tenant, tid(tenant))
    t.status = TenantStatus.SUSPENDED
    db.commit()
    with pytest.raises(ledger.TenantSuspended):
        ledger.check(db, t, "s1", 1000, today=TODAY)
    _, created = ledger.charge(db, tid(tenant), "s1", "a", 1000, today=TODAY)  # in flight when it was suspended
    assert created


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


def test_concurrent_last_minute_attempts_each_charge_once_and_the_next_is_blocked(tenant):
    """Both attempts passed preflight with 5 min left: both are charged exactly once; the next new one is blocked."""
    gen = get_session()
    s = next(gen)
    ledger.charge(s, tid(tenant), "s1", "seed", 15 * MIN, today=TODAY)
    gen.close()
    results: list[tuple[str, bool]] = []

    def worker(key: str):
        g = get_session()
        sess = next(g)
        try:
            e, created = ledger.charge(sess, tid(tenant), "s1", key, 5 * MIN, today=TODAY)
            results.append((key, created and e.over_limit))
        finally:
            g.close()

    keys = ["x", "y", "x", "y", "x"]  # two real attempts, retried concurrently
    threads = [threading.Thread(target=worker, args=(k,)) for k in keys]
    [th.start() for th in threads]
    [th.join() for th in threads]
    gen = get_session()
    s = next(gen)
    t = s.get(Tenant, tid(tenant))
    st = ledger.standing(s, t, "s1", TODAY)
    assert st.student_used_ms == 25 * MIN  # 15 + 5 + 5: each attempt once, no duplicates
    assert sum(1 for _, flagged in results if flagged) == 1  # exactly one of the two crossed the limit
    with pytest.raises(ledger.StudentQuotaExceeded):
        ledger.check(s, t, "s1", 1000, today=TODAY)
    gen.close()


@pytest.mark.parametrize(
    "bad",
    [
        {"cost_micro_usd": 80, "speech_cost_micro_usd": 100, "feedback_cost_micro_usd": -20},
        {"speech_cost_micro_usd": -1},
        {"feedback_tokens_out": -5},
        {"deepseek_tokens_cached": -5},
    ],
)
def test_no_part_of_a_cost_or_token_count_can_be_negative(db, tenant, bad):
    with pytest.raises(IntegrityError, match="ck_ledger_parts_not_negative"):
        ledger.charge(db, tid(tenant), "s1", "a", 1000, Measurements(**bad), today=TODAY)
    db.rollback()
    ledger.charge(db, tid(tenant), "s1", "a", 1000, Measurements(cost_micro_usd=5), today=TODAY)  # unsplit is allowed

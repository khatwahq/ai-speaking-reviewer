"""Admin track: repeatable decisions, paging, idempotency, packs, grants and the usage report. Sample data only."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from speaking_reviewer import ledger
from speaking_reviewer.main import app
from speaking_reviewer.models import UsageEntry
from tests.conftest import ADMIN

MIN = 60_000
PACKS = [{"id": "small", "minutes": 100, "price_minor": 700}, {"id": "big", "minutes": 400, "price_minor": 2500}]


def _ask(client, tenant, **body):
    r = client.post("/v1/extra-requests", json=body, headers=tenant["headers"])
    assert r.status_code == 201, r.text
    return r.json()


def _limit(client, tenant):
    return client.get("/v1/quota", headers=tenant["headers"]).json()["tenant_limit_ms"]


def _cycle(client, tenant):
    return client.get(f"/admin/tenants/{tenant['id']}/standing", headers=ADMIN).json()["cycle_start"]


def test_repeat_decision_returns_unchanged_record(client, tenant):
    rid = _ask(client, tenant, minutes=10)["id"]
    url = f"/admin/extra-requests/{rid}"
    first = client.post(f"{url}/approve", json={"decided_by": "u-1"}, headers=ADMIN)
    again = client.post(f"{url}/approve", json={"decided_by": "u-2"}, headers=ADMIN)
    assert first.status_code == again.status_code == 200
    assert again.json() == first.json() and again.json()["decided_by"] == "u-1"
    assert client.post(f"{url}/reject", headers=ADMIN).status_code == 409
    assert _limit(client, tenant) == 110 * MIN
    assert client.get(url, headers=ADMIN).json() == first.json()
    assert client.get(f"/admin/extra-requests/{uuid.uuid4()}", headers=ADMIN).status_code == 404
    assert "decided_by" not in client.get("/v1/extra-requests", headers=tenant["headers"]).json()[0]


def test_approve_only_into_the_expected_cycle(client, tenant):
    rid = _ask(client, tenant, minutes=10)["id"]
    url = f"/admin/extra-requests/{rid}/approve"
    start = _cycle(client, tenant)
    assert client.post(url, json={"expected_cycle_start": "2000-01-01"}, headers=ADMIN).status_code == 409
    assert _limit(client, tenant) == 100 * MIN
    r = client.post(url, json={"expected_cycle_start": start}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["cycle_start"] == start and r.json()["decided_by"] is None


def test_extra_requests_paging_and_tenant_filter(client, tenant):
    ids = [_ask(client, tenant, minutes=m)["id"] for m in (1, 2, 3, 4, 5)]
    everything = client.get("/admin/extra-requests", headers=ADMIN)
    assert [x["id"] for x in everything.json()] == ids and "x-next-cursor" not in everything.headers
    seen, params = [], {"limit": 2, "tenant_id": tenant["id"]}
    while True:
        r = client.get("/admin/extra-requests", params=params, headers=ADMIN)
        seen += [x["id"] for x in r.json()]
        if "x-next-cursor" not in r.headers:
            break
        params["cursor"] = r.headers["x-next-cursor"]
    assert seen == ids
    assert client.get(f"/admin/extra-requests?tenant_id={uuid.uuid4()}", headers=ADMIN).json() == []
    for bad in ("limit=0", "limit=201", "cursor=zzz"):
        assert client.get(f"/admin/extra-requests?{bad}", headers=ADMIN).status_code == 422


def test_key_creation_is_idempotent(client, tenant):
    url = f"/admin/tenants/{tenant['id']}/keys"
    headers = {**ADMIN, "Idempotency-Key": "click-1"}
    first = client.post(url, json={"label": "a"}, headers=headers)
    again = client.post(url, json={"label": "a"}, headers=headers)
    assert first.status_code == 201 and first.json()["key"]
    assert again.status_code == 200 and "key" not in again.json() and again.json()["id"] == first.json()["id"]
    assert client.post(url, json={"label": "b"}, headers=headers).status_code == 409
    assert len(client.get(url, headers=ADMIN).json()) == 2  # the fixture's key and one new


def test_concurrent_double_click_creates_one_request(tenant):
    headers = {**tenant["headers"], "Idempotency-Key": "click-1"}

    def send(_):
        return TestClient(app).post("/v1/extra-requests", json={"minutes": 10}, headers=headers)

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(send, range(4)))
    assert {r.status_code for r in replies} == {201} and len({r.json()["id"] for r in replies}) == 1
    changed = TestClient(app).post("/v1/extra-requests", json={"minutes": 11}, headers=headers)
    assert changed.status_code == 409


def test_packs_versioned_put_and_tenant_read(client, tenant):
    url = f"/admin/tenants/{tenant['id']}/packs"
    empty = {"version": 0, "currency": "USD", "packs": []}
    assert client.get(url, headers=ADMIN).json() == empty
    assert client.get("/v1/packs", headers=tenant["headers"]).json() == empty
    r = client.put(url, json={"version": 0, "packs": PACKS}, headers=ADMIN)
    assert r.status_code == 200 and r.json() == {"version": 1, "currency": "USD", "packs": PACKS}
    assert client.put(url, json={"version": 0, "packs": []}, headers=ADMIN).status_code == 409
    assert client.get("/v1/packs", headers=tenant["headers"]).json() == r.json()
    for bad in (
        [{"id": "a", "minutes": 1, "price_minor": 1.0}],
        [{"id": "a", "minutes": 0, "price_minor": 1}],
        [{"id": "a", "minutes": 1, "price_minor": -1}],
        [PACKS[0], PACKS[0]],
    ):
        assert client.put(url, json={"version": 1, "packs": bad}, headers=ADMIN).status_code == 422
    assert client.put(url, json={"version": 1, "currency": "X", "packs": []}, headers=ADMIN).status_code == 422
    assert client.get(f"/admin/tenants/{uuid.uuid4()}/packs", headers=ADMIN).status_code == 404
    assert client.get(url).status_code == 401


def test_request_by_pack_keeps_the_price_snapshot(client, tenant):
    url = f"/admin/tenants/{tenant['id']}/packs"
    client.put(url, json={"version": 0, "packs": PACKS}, headers=ADMIN)
    req = _ask(client, tenant, pack_id="small")
    assert (req["ms"], req["pack_id"], req["price_minor"], req["currency"]) == (100 * MIN, "small", 700, "USD")
    client.put(url, json={"version": 1, "packs": [{**PACKS[0], "price_minor": 900}]}, headers=ADMIN)
    stored = client.get(f"/admin/extra-requests/{req['id']}", headers=ADMIN).json()
    assert stored["price_minor"] == 700
    for bad in ({"pack_id": "big"}, {"pack_id": "small", "minutes": 5}, {"note": "nothing"}):
        assert client.post("/v1/extra-requests", json=bad, headers=tenant["headers"]).status_code == 422
    plain = _ask(client, tenant, minutes=5)
    assert plain["pack_id"] is plain["price_minor"] is plain["currency"] is None


def test_manual_grant_is_idempotent(client, tenant):
    url = f"/admin/tenants/{tenant['id']}/grants"
    body = {"minutes": 30, "reason": "goodwill", "idempotency_key": "g-1", "decided_by": "u-1"}
    first = client.post(url, json=body, headers=ADMIN)
    again = client.post(url, json=body, headers=ADMIN)
    assert first.status_code == 201 and again.status_code == 200 and again.json() == first.json()
    assert first.json()["ms"] == 30 * MIN and first.json()["cycle_start"] == _cycle(client, tenant)
    assert _limit(client, tenant) == 130 * MIN
    assert client.post(url, json={**body, "minutes": 31}, headers=ADMIN).status_code == 409
    moved = {**body, "idempotency_key": "g-2", "expected_cycle_start": "2000-01-01"}
    assert client.post(url, json=moved, headers=ADMIN).status_code == 409
    assert client.post(url, json={**body, "minutes": 1.0}, headers=ADMIN).status_code == 422
    assert _limit(client, tenant) == 130 * MIN


def test_usage_report(client, tenant, db):
    client.put(f"/admin/tenants/{tenant['id']}/packs", json={"version": 0, "packs": PACKS}, headers=ADMIN)
    rid = _ask(client, tenant, pack_id="small")["id"]
    client.post(f"/admin/extra-requests/{rid}/approve", headers=ADMIN)
    _ask(client, tenant, pack_id="big")  # still pending: not counted
    grant = {"minutes": 3, "reason": "r", "idempotency_key": "g"}
    client.post(f"/admin/tenants/{tenant['id']}/grants", json=grant, headers=ADMIN)
    for key in ("a", "b"):
        ledger.charge(db, uuid.UUID(tenant["id"]), "s1", key, 7000, ledger.Measurements("stub", 0, 0, 0, 40, 500))
    # A later plan change must not rewrite the pool the usage was charged under.
    client.patch(f"/admin/tenants/{tenant['id']}", json={"changed_by": "u-1", "pool_minutes": 999}, headers=ADMIN)

    start = _cycle(client, tenant)
    period = {"from": start, "to": start}
    report = client.get("/admin/reports/usage", params=period, headers=ADMIN).json()
    amounts = {
        "attempts": 2,
        "billed_ms": 14000,
        "extra_ms": 100 * MIN,
        "grant_ms": 3 * MIN,
        "cost_micro_usd": 80,
        "storage_bytes": 1000,
        "pack_amount_minor": 700,
        "currency": "USD",
    }
    assert report["rows"] == [
        {"tenant_id": tenant["id"], "slug": "acme", "cycle_start": start, "pool_ms": 100 * MIN, **amounts}
    ]
    assert report["totals"] == amounts and report["from"] == report["to"] == start

    later = (ledger.date.fromisoformat(start) + timedelta(days=1)).isoformat()
    none = client.get("/admin/reports/usage", params={"from": later, "to": later}, headers=ADMIN).json()
    assert none["rows"] == [] and none["totals"]["attempts"] == 0
    other = client.get("/admin/reports/usage", params={**period, "tenant_id": str(uuid.uuid4())}, headers=ADMIN)
    assert other.json()["rows"] == []
    for bad in ({"from": later, "to": start}, {"from": "2000-01-01", "to": start}, {"from": start}):
        assert client.get("/admin/reports/usage", params=bad, headers=ADMIN).status_code == 422


def test_a_decided_request_cannot_be_flipped_either_way(client, tenant):
    approved = _ask(client, tenant, minutes=10)["id"]
    rejected = _ask(client, tenant, minutes=20)["id"]
    assert client.post(f"/admin/extra-requests/{approved}/approve", headers=ADMIN).status_code == 200
    assert client.post(f"/admin/extra-requests/{rejected}/reject", headers=ADMIN).status_code == 200
    r = client.post(f"/admin/extra-requests/{approved}/reject", headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"] == "already approved"
    r = client.post(f"/admin/extra-requests/{rejected}/approve", headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"] == "already rejected"
    assert _limit(client, tenant) == 110 * MIN  # only the approved 10 minutes were added


def _costs(client, **params):
    r = client.get("/admin/reports/costs", params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def _charge(db, tenant, key, speech, feedback, provider, at=None):
    m = ledger.Measurements(
        "azure",
        cost_micro_usd=(speech or 0) + (feedback or 0) if speech is not None else 40,
        feedback_provider=provider,
        speech_cost_micro_usd=speech,
        feedback_cost_micro_usd=feedback,
    )
    if at is None:
        ledger.charge(db, uuid.UUID(tenant["id"]), "s1", key, 7000, m)
        return
    # The ledger cannot be edited afterwards, so a row from another day is written with its date.
    owner = {"tenant_id": uuid.UUID(tenant["id"]), "student_ref": "s1", "idempotency_key": key}
    db.add(UsageEntry(**owner, cycle_start=at.date(), billed_ms=7000, created_at=at, **asdict(m)))
    db.commit()


def test_cost_report_splits_by_provider_and_adds_up(client, tenant, db):
    _charge(db, tenant, "a", 100, 7, "anthropic")
    _charge(db, tenant, "b", 200, 9, "anthropic")
    _charge(db, tenant, "c", 300, 5, "deepseek")
    _charge(db, tenant, "d", 400, 0, "template")
    _charge(db, tenant, "old", None, None, "")  # charged before the split existed: 40, parts unknown
    amounts = {
        "attempts": 5,
        "billed_ms": 35000,
        "speech_micro_usd": 1000,
        "feedback": [
            {"provider": "anthropic", "micro_usd": 16},
            {"provider": "deepseek", "micro_usd": 5},
            {"provider": "template", "micro_usd": 0},
        ],
        "unsplit_micro_usd": 40,
        "cost_micro_usd": 1061,
        "references": {"count": 0, "billed_ms": 0, "cost_micro_usd": 0},
    }
    report = _costs(client)  # no dates: lifetime
    assert report == {"from": None, "to": None, "rows": [{"tenant_id": tenant["id"], **amounts}], "totals": amounts}


def test_cost_report_keeps_tenants_apart(client, tenant, db):
    body = {"slug": "beta", "name": "Beta", "pool_minutes": 100, "default_student_minutes": 20}
    other = client.post("/admin/tenants", json=body, headers=ADMIN).json()
    _charge(db, tenant, "a", 100, 7, "anthropic")
    _charge(db, other, "a", 200, 9, "anthropic")  # the same attempt id in another tenant is another charge
    _charge(db, other, "b", 300, 5, "deepseek")
    report = _costs(client)
    rows = {r["tenant_id"]: r for r in report["rows"]}
    mine, theirs = rows[tenant["id"]], rows[other["id"]]
    assert (mine["attempts"], mine["speech_micro_usd"], mine["cost_micro_usd"]) == (1, 100, 107)
    assert mine["feedback"] == [{"provider": "anthropic", "micro_usd": 7}]
    assert (theirs["attempts"], theirs["speech_micro_usd"], theirs["cost_micro_usd"]) == (2, 500, 514)
    assert theirs["feedback"] == [
        {"provider": "anthropic", "micro_usd": 9},
        {"provider": "deepseek", "micro_usd": 5},
    ]
    assert report["totals"]["feedback"][0] == {"provider": "anthropic", "micro_usd": 16}
    assert report["totals"]["cost_micro_usd"] == 621


def test_cost_report_days_are_local_and_both_included(client, tenant, db):
    # Cairo is UTC+2 in December: 22:00 UTC on the 9th is already the 10th there.
    _charge(db, tenant, "before", 1, 0, "template", datetime(2026, 12, 9, 21, 59, 59, tzinfo=UTC))
    _charge(db, tenant, "first", 10, 0, "template", datetime(2026, 12, 9, 22, 0, tzinfo=UTC))
    _charge(db, tenant, "last", 100, 0, "template", datetime(2026, 12, 10, 21, 59, 59, tzinfo=UTC))
    _charge(db, tenant, "after", 1000, 0, "template", datetime(2026, 12, 10, 22, 0, tzinfo=UTC))
    day = "2026-12-10"
    assert _costs(client, **{"from": day, "to": day})["totals"]["cost_micro_usd"] == 110
    assert _costs(client, **{"from": day, "to": day, "tz": "UTC"})["totals"]["cost_micro_usd"] == 1100
    assert _costs(client, **{"from": day})["totals"]["cost_micro_usd"] == 1110
    assert _costs(client, to=day)["totals"]["cost_micro_usd"] == 111
    empty = _costs(client, **{"from": "2027-01-01"})
    assert empty["rows"] == [] and empty["totals"]["cost_micro_usd"] == 0


def test_cost_report_refuses_bad_input_and_needs_the_admin_key(client, tenant):
    bad = (
        {"tz": "Mars/Base"},
        {"tz": "posixrules"},
        {"tz": "../etc/passwd"},
        {"tz": ""},
        {"from": "2026-12-11", "to": "2026-12-10"},
        {"from": "0001-01-01"},
        {"to": "9999-12-31"},
    )
    for params in bad:
        assert client.get("/admin/reports/costs", params=params, headers=ADMIN).status_code == 422, params
    assert client.get("/admin/reports/costs", headers=tenant["headers"]).status_code in (401, 403)


def _spend(client, start="2026-12-01", end="2026-12-31", **params):
    query = {"from": start, "to": end, **params}
    r = client.get("/admin/reports/provider-spend", params=query, headers=ADMIN)
    assert r.status_code == 200, r.text
    report = r.json()
    providers = {p["id"]: p for p in report["providers"]}
    assert list(providers) == ["azure_speech", "anthropic", "deepseek"]
    parts = sum(p["total_micro_usd"] for p in providers.values()) + report["unsplit_total_micro_usd"]
    assert parts == report["total_micro_usd"] == _costs(client)["totals"]["cost_micro_usd"]
    return report, providers


def test_provider_spend_by_day_and_lifetime(client, tenant, db):
    body = {"slug": "beta", "name": "Beta", "pool_minutes": 100, "default_student_minutes": 20}
    other = client.post("/admin/tenants", json=body, headers=ADMIN).json()
    _charge(db, tenant, "nov", 1000, 50, "anthropic", datetime(2026, 11, 20, 12, 0, tzinfo=UTC))
    _charge(db, tenant, "a", 100, 7, "anthropic", datetime(2026, 12, 9, 21, 59, 59, tzinfo=UTC))
    _charge(db, tenant, "b", 200, 5, "deepseek", datetime(2026, 12, 9, 22, 0, tzinfo=UTC))
    _charge(db, other, "c", 300, 0, "template", datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    _charge(db, tenant, "old", None, None, "", datetime(2026, 12, 12, 12, 0, tzinfo=UTC))
    report, by_id = _spend(client)
    assert (report["from"], report["to"], report["tz"], report["currency"]) == (
        "2026-12-01",
        "2026-12-31",
        "Africa/Cairo",
        "USD",
    )
    assert datetime.fromisoformat(report["as_of"]).tzinfo is not None
    assert report["unsplit_total_micro_usd"] == 40  # shown, never guessed or dropped
    # In Cairo (UTC+2 in December) "b" is already the 10th. November is in the lifetime total only.
    assert by_id["azure_speech"] == {
        "id": "azure_speech",
        "total_micro_usd": 1600,
        "uncharged_micro_usd": 0,
        "first_day": "2026-11-20",
        "days": [{"day": "2026-12-09", "micro_usd": 100}, {"day": "2026-12-10", "micro_usd": 500}],
        "balance": None,
    }
    assert by_id["anthropic"]["total_micro_usd"] == 57
    assert by_id["anthropic"]["days"] == [{"day": "2026-12-09", "micro_usd": 7}]
    assert by_id["deepseek"]["days"] == [{"day": "2026-12-10", "micro_usd": 5}]
    # The borders are local days, both included; UTC puts "b" on the 9th.
    assert _spend(client, "2026-12-10", "2026-12-10")[1]["azure_speech"]["days"] == [
        {"day": "2026-12-10", "micro_usd": 500}
    ]
    assert _spend(client, tz="UTC")[1]["azure_speech"]["days"][0] == {"day": "2026-12-09", "micro_usd": 300}


def test_provider_spend_without_any_usage(client, tenant):
    report, by_id = _spend(client)
    assert report["total_micro_usd"] == 0
    empty = {"total_micro_usd": 0, "uncharged_micro_usd": 0, "first_day": None, "days": [], "balance": None}
    assert by_id["deepseek"] == {"id": "deepseek", **empty}


def test_provider_spend_refuses_bad_input_and_needs_the_admin_key(client, tenant):
    url, good = "/admin/reports/provider-spend", {"from": "2026-12-01", "to": "2027-01-31"}
    assert client.get(url, params=good, headers=ADMIN).status_code == 200  # 62 days
    bad = ({"to": "2027-02-01"}, {"to": "2026-11-30"}, {"tz": "Mars/Base"}, {"tz": ""})
    for change in bad:
        assert client.get(url, params={**good, **change}, headers=ADMIN).status_code == 422, change
    assert client.get(url, headers=ADMIN).status_code == 422
    assert client.get(url, params=good, headers=tenant["headers"]).status_code in (401, 403)


def _activity(client, start="2026-12-01", end="2026-12-31", **params):
    query = {"from": start, "to": end, **params}
    r = client.get("/admin/reports/activity", params=query, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert "secret-student" not in r.text  # counts only
    return {t["slug"]: t for t in r.json()["tenants"]}


def test_activity_counts_distinct_students_per_day_30_days_and_lifetime(client, tenant, db):
    body = {"slug": "beta", "name": "Beta", "pool_minutes": 100, "default_student_minutes": 20}
    other = client.post("/admin/tenants", json=body, headers=ADMIN).json()
    client.post("/admin/tenants", json={**body, "slug": "quiet"}, headers=ADMIN)
    rows = [
        (tenant, "secret-student-1", datetime(2026, 10, 1, 12, tzinfo=UTC)),  # lifetime only
        (tenant, "secret-student-2", datetime(2026, 12, 1, 21, 59, 59, tzinfo=UTC)),  # the 1st: outside the 30 days
        (tenant, "secret-student-3", datetime(2026, 12, 1, 22, 0, tzinfo=UTC)),  # already the 2nd in Cairo: inside
        (tenant, "secret-student-3", datetime(2026, 12, 10, 12, tzinfo=UTC)),
        (tenant, "secret-student-3", datetime(2026, 12, 10, 13, tzinfo=UTC)),
        (tenant, "secret-student-4", datetime(2026, 12, 10, 14, tzinfo=UTC)),
        (other, "secret-student-3", datetime(2026, 12, 10, 14, tzinfo=UTC)),  # the same ref at another client
    ]
    for i, (who, student, at) in enumerate(rows):
        owner = {"tenant_id": uuid.UUID(who["id"]), "student_ref": student, "idempotency_key": f"a{i}"}
        db.add(UsageEntry(**owner, cycle_start=at.date(), billed_ms=7000, created_at=at))
    db.commit()
    found = _activity(client)
    acme = found["acme"]
    assert acme["total"] == {"students": 4, "attempts": 6, "billed_ms": 42000}
    assert acme["last_30d"] == {"students": 2, "attempts": 4, "billed_ms": 28000}  # not 1 + 2 from the days
    assert acme["days"] == [
        {"day": "2026-12-01", "students": 1, "attempts": 1, "billed_ms": 7000},
        {"day": "2026-12-02", "students": 1, "attempts": 1, "billed_ms": 7000},
        {"day": "2026-12-10", "students": 2, "attempts": 3, "billed_ms": 21000},
    ]
    assert found["beta"]["total"]["students"] == 1
    assert found["quiet"]["total"] == {"students": 0, "attempts": 0, "billed_ms": 0} and found["quiet"]["days"] == []
    assert [d["day"] for d in _activity(client, "2026-12-02", "2026-12-02")["acme"]["days"]] == ["2026-12-02"]


def test_activity_refuses_bad_input_and_needs_the_admin_key(client, tenant):
    url, good = "/admin/reports/activity", {"from": "2026-12-01", "to": "2027-01-31"}
    assert client.get(url, params=good, headers=ADMIN).status_code == 200
    for change in ({"to": "2027-02-01"}, {"to": "2026-11-30"}, {"tz": "Mars/Base"}):
        assert client.get(url, params={**good, **change}, headers=ADMIN).status_code == 422, change
    assert client.get(url, params=good, headers=tenant["headers"]).status_code in (401, 403)

"""Balance readings: stored append-only, at most hourly, and a failure keeps the last one."""

import logging
import threading
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import httpx2
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from speaking_reviewer import balances
from speaking_reviewer.config import Settings
from speaking_reviewer.models import ProviderBalance, ProviderCostReport, ProviderReading

from .conftest import ADMIN

KEY = "not-a-real-key-not-a-real-key"
SETTINGS = Settings(deepseek_api_key=KEY)


def _info(currency="USD", total="12.34", granted="2.34", topped_up="10.00"):
    return {
        "currency": currency,
        "total_balance": total,
        "granted_balance": granted,
        "topped_up_balance": topped_up,
    }


def _reply(*infos, status=200):
    return httpx.MockTransport(
        lambda _: httpx.Response(status, json={"is_available": True, "balance_infos": list(infos)})
    )


def _store(db, *infos, read_at):
    for i in infos:
        db.add(
            ProviderBalance(
                provider="deepseek",
                currency=i["currency"],
                total=i["total_balance"],
                granted=i["granted_balance"],
                topped_up=i["topped_up_balance"],
                read_at=read_at,
            )
        )
    db.commit()


def _shown(client):
    params = {"from": "2026-12-01", "to": "2026-12-31"}
    r = client.get("/admin/reports/provider-spend", params=params, headers=ADMIN)
    assert r.status_code == 200 and KEY not in r.text
    return {p["id"]: p["balance"] for p in r.json()["providers"]}


def _count(db):
    return db.scalar(select(func.count()).select_from(ProviderBalance))


def test_a_reading_is_stored_and_shown(client, db):
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json={"is_available": True, "balance_infos": [_info()]})

    assert _shown(client) == {"azure_speech": None, "anthropic": None, "deepseek": None}
    assert balances.snapshot(db, SETTINGS, httpx.MockTransport(answer))
    assert (seen[0].method, str(seen[0].url)) == ("GET", "https://api.deepseek.com/user/balance")
    assert seen[0].headers["Authorization"] == f"Bearer {KEY}"
    shown = _shown(client)
    assert (shown["azure_speech"], shown["anthropic"]) == (None, None)
    assert (shown["deepseek"]["amount"], shown["deepseek"]["currency"]) == ("12.34", "USD")
    assert datetime.now(UTC) - datetime.fromisoformat(shown["deepseek"]["read_at"]) < timedelta(minutes=1)


def test_at_most_one_reading_an_hour_and_none_without_a_key(db):
    assert not balances.snapshot(db, Settings(deepseek_api_key=""), _reply(_info()))
    assert balances.snapshot(db, SETTINGS, _reply(_info()))
    assert not balances.snapshot(db, SETTINGS, _reply(_info()))
    assert _count(db) == 1


def test_many_workers_make_one_call_and_hold_nothing_during_it(db):
    calls = []

    def answer(_):
        calls.append(1)
        sessions = balances.get_session()
        other = next(sessions)  # another worker arrives while this call is running
        other.execute(text("SET LOCAL lock_timeout = '1s'"))
        assert not balances.snapshot(other, SETTINGS, httpx.MockTransport(answer))
        sessions.close()
        return httpx.Response(200, json={"is_available": True, "balance_infos": [_info()]})

    assert balances.snapshot(db, SETTINGS, httpx.MockTransport(answer))
    assert len(calls) == 1 and _count(db) == 1


@pytest.mark.parametrize(
    ("header", "minutes"), [(None, 60), ("5", 60), ("7200", 120), ("99999999", 24 * 60), ("soon", 60)]
)
def test_after_a_failure_all_workers_wait_together(db, header, minutes):
    headers = {} if header is None else {"Retry-After": header}
    calls = []

    def limited(_):
        calls.append(1)
        return httpx.Response(429, headers=headers)

    for _ in range(3):
        assert not balances.snapshot(db, SETTINGS, httpx.MockTransport(limited))
    assert len(calls) == 1
    wait = db.scalar(select(ProviderReading.next_try_at)) - datetime.now(UTC)
    assert timedelta(minutes=minutes - 1) < wait <= timedelta(minutes=minutes)
    db.execute(text("UPDATE provider_readings SET next_try_at = now() - interval '1 second'"))
    db.commit()
    assert balances.snapshot(db, SETTINGS, _reply(_info()))


def test_a_clock_that_was_wrong_does_not_stop_the_readings(client, db):
    _store(db, _info(total="1.00"), read_at=datetime.now(UTC) + timedelta(days=400))
    db.add(ProviderReading(name="deepseek balance", next_try_at=datetime.now(UTC) + timedelta(days=400)))
    db.commit()
    assert _shown(client)["deepseek"] is None
    assert balances.snapshot(db, SETTINGS, _reply(_info(total="2.00")))
    assert _shown(client)["deepseek"]["amount"] == "2.00"


@pytest.mark.parametrize(("sent", "kept"), [("0012.30", "12.30"), ("-0.45", "-0.45"), ("0", "0"), ("7", "7")])
def test_plain_amounts_are_kept(sent, kept):
    assert balances._amount(sent) == kept


@pytest.mark.parametrize(
    "bad", ["1_000", "1E+30", "\u0661\u0662", "12.30\n", " 1", "+1", "1,5", ".5", "", "Infinity", None, 5]
)
def test_anything_but_a_plain_decimal_is_refused(bad):
    with pytest.raises(ValueError):
        balances._amount(bad)


def test_an_answer_that_drips_or_never_ends_is_cut(monkeypatch):
    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(200):
                yield b" " * 1000

    endless = httpx.MockTransport(lambda _: httpx.Response(200, stream=Drip()))
    with pytest.raises(balances.BalanceError, match="too slow or too long"):
        balances.read_deepseek(SETTINGS, endless)
    monkeypatch.setattr(balances, "CALL_SECONDS", -1)
    with pytest.raises(balances.BalanceError, match="too slow or too long"):
        balances.read_deepseek(SETTINGS, _reply(_info()))


def _raise(request):
    raise httpx.ConnectError(f"boom {KEY}")


@pytest.mark.parametrize(
    "transport",
    [
        _reply(_info(), status=401),
        _reply(_info(), status=500),
        _reply(),
        _reply(_info(currency="EUR")),
        _reply(_info(total="lots")),
        _reply(_info(total="NaN")),
        _reply(_info(total=12.34)),
        httpx.MockTransport(lambda _: httpx.Response(200, text=f"<html>{KEY}")),
        httpx.MockTransport(lambda _: httpx.Response(200, json=[])),
        httpx.MockTransport(_raise),
    ],
)
def test_a_failure_keeps_the_last_reading_and_never_logs_the_key(client, db, caplog, transport):
    old = datetime.now(UTC) - timedelta(hours=3)
    _store(db, _info(total="9.99"), read_at=old)
    with caplog.at_level(logging.DEBUG):
        assert not balances.snapshot(db, SETTINGS, transport)
    assert _count(db) == 1
    shown = _shown(client)["deepseek"]
    assert shown["amount"] == "9.99" and datetime.fromisoformat(shown["read_at"]) == old
    assert "could not read deepseek" in caplog.text and KEY not in caplog.text


def test_two_currencies_show_the_one_that_holds_money(client, db):
    now = datetime.now(UTC)
    _store(db, _info(total="99.00"), read_at=now - timedelta(hours=2))  # an older reading is not mixed in
    _store(db, _info(total="0.00"), _info(currency="CNY", total="110.00"), read_at=now - timedelta(hours=1))
    assert _shown(client)["deepseek"]["currency"] == "CNY"
    _store(db, _info(currency="CNY", total="110.00"), _info(total="5.00"), read_at=now)
    assert (_shown(client)["deepseek"]["currency"], _shown(client)["deepseek"]["amount"]) == ("USD", "5.00")


def test_readings_are_append_only(db):
    _store(db, _info(), read_at=datetime.now(UTC))
    for sql in (
        "UPDATE provider_balances SET total = '1'",
        "DELETE FROM provider_balances",
        "TRUNCATE provider_balances",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(sql))
        db.rollback()
    assert _count(db) == 1


def test_the_worker_thread_survives_errors_and_stops(monkeypatch):
    stop, calls = threading.Event(), []

    def fail(*_):
        calls.append(1)
        if calls.count(1) == 2:
            stop.set()
        raise RuntimeError("database down")

    monkeypatch.setattr(balances, "snapshot", fail)
    monkeypatch.setattr(balances, "CHECK_SECONDS", 0)
    monkeypatch.setattr(balances, "snapshot_costs", lambda *_: calls.append("costs"))
    balances.keep_reading(stop)
    assert calls == [1, "costs", 1, "costs"]  # one that fails does not stop the other


ADMIN_KEY = "not-a-real-admin-key-not-real"
WITH_ADMIN = Settings(anthropic_admin_key=ADMIN_KEY)


def _cost(*amounts, refreshed="2026-12-25T08:00:00Z", currency="USD"):
    row = {"group": {}, "starting_at": "2026-12-01T00:00:00Z", "ending_at": "2026-12-25T11:00:00Z"}
    costs = [{"amount": a, "list_amount": a, "currency": currency, "requests": 1} for a in amounts]
    data = [{**row, "cost": c} for c in costs]
    return {"data": data, "has_more": False, "next_page": None, "data_refreshed_at": refreshed}


def _sdk(answer):
    http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(answer))
    return anthropic.Anthropic(api_key=ADMIN_KEY, max_retries=0, http_client=http)


def _money(client):
    r = client.get("/admin/providers/balances", headers=ADMIN)
    assert r.status_code == 200 and KEY not in r.text and ADMIN_KEY not in r.text
    return {p["id"]: p for p in r.json()["providers"]}


def test_anthropic_costs_ask_for_two_utc_months():
    seen = []

    def answer(request):
        seen.append(request)
        return httpx2.Response(200, json=_cost("41280.500000"))

    now = datetime(2027, 1, 15, 10, 30, tzinfo=UTC)
    rows = balances.read_anthropic_costs(WITH_ADMIN, now, _sdk(answer))
    assert [(str(r["month"]), r["amount_cents"]) for r in rows] == [
        ("2026-12-01", "41280.500000"),
        ("2027-01-01", "41280.500000"),
    ]
    asked = [[datetime.fromisoformat(r.url.params[k]) for k in ("starting_at", "ending_at")] for r in seen]
    january = datetime(2027, 1, 1, tzinfo=UTC)
    assert asked == [[datetime(2026, 12, 1, tzinfo=UTC), january], [january, now]]
    assert seen[0].url.path == "/v1/organizations/analytics/cost"
    assert seen[0].headers["Authorization"] == f"Bearer {ADMIN_KEY}"


def test_the_first_hour_of_a_month_and_a_month_without_data_are_skipped():
    now = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)
    rows = balances.read_anthropic_costs(WITH_ADMIN, now, _sdk(lambda _: httpx2.Response(200, json=_cost("1"))))
    assert [str(r["month"]) for r in rows] == ["2026-12-01"]
    empty = _cost(refreshed=None)
    assert balances.read_anthropic_costs(WITH_ADMIN, now, _sdk(lambda _: httpx2.Response(200, json=empty))) == []


def test_costs_are_read_once_a_day_and_shown_in_dollars(client, db):
    sdk = _sdk(lambda _: httpx2.Response(200, json=_cost("41280.500000")))
    assert _money(client)["anthropic"]["reported_costs"] == []
    assert not balances.snapshot_costs(db, Settings(anthropic_admin_key=""), sdk)
    assert balances.snapshot_costs(db, WITH_ADMIN, sdk)
    assert not balances.snapshot_costs(db, WITH_ADMIN, sdk)
    shown = _money(client)["anthropic"]
    assert shown["billing"] == "prepaid" and shown["balance"] is None
    assert {(float(c["amount"]), c["currency"]) for c in shown["reported_costs"]} == {(412.805, "USD")}
    months = [c["month"] for c in shown["reported_costs"]]
    assert months == sorted(months, reverse=True) and 1 <= len(months) <= 2


@pytest.mark.parametrize(
    "answer",
    [
        lambda _: httpx2.Response(401, json={"error": {"type": "authentication_error", "message": ADMIN_KEY}}),
        lambda _: httpx2.Response(200, json=_cost("1", currency="EUR")),
        lambda _: httpx2.Response(200, json=_cost("lots")),
        lambda _: httpx2.Response(200, text="<html>"),
    ],
)
def test_a_failed_cost_reading_keeps_the_last_one(client, db, caplog, answer):
    old = datetime.now(UTC) - timedelta(days=2)
    amount = {"amount_cents": "100", "currency": "USD"}
    month = old.date().replace(day=1)
    db.add(ProviderCostReport(provider="anthropic", month=month, data_until=old, read_at=old, **amount))
    db.commit()
    assert not balances.snapshot_costs(db, WITH_ADMIN, _sdk(answer))
    (shown,) = _money(client)["anthropic"]["reported_costs"]
    assert shown["amount"] == "1" and datetime.fromisoformat(shown["read_at"]) == old
    assert "could not read anthropic costs" in caplog.text and ADMIN_KEY not in caplog.text


def test_the_balance_object_is_the_same_in_both_answers(client, db):
    _store(db, _info(), read_at=datetime.now(UTC))
    money = _money(client)
    assert list(money) == ["azure_speech", "anthropic", "deepseek"]
    assert money["deepseek"]["balance"] == _shown(client)["deepseek"]
    assert (money["deepseek"]["granted"], money["deepseek"]["topped_up"]) == ("2.34", "10.00")
    assert (money["azure_speech"]["billing"], money["azure_speech"]["balance"]) == ("postpaid", None)


def test_cost_reports_are_append_only_and_the_route_needs_the_admin_key(client, tenant, db):
    for sql in ("DELETE FROM provider_cost_reports", "TRUNCATE provider_cost_reports"):
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(sql))
        db.rollback()
    assert client.get("/admin/providers/balances", headers=tenant["headers"]).status_code in (401, 403)


def test_the_cost_report_never_follows_a_redirect(monkeypatch):
    made = []
    failing = _sdk(lambda _: httpx2.Response(500))
    real, real_sdk = anthropic.DefaultHttpxClient, anthropic.Anthropic
    monkeypatch.setattr(anthropic, "DefaultHttpxClient", lambda **kw: made.append(kw) or real(**kw))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: failing)
    with pytest.raises(balances.BalanceError):
        balances.read_anthropic_costs(WITH_ADMIN, datetime(2027, 1, 15, tzinfo=UTC))
    assert made[0] == {"follow_redirects": False}

    def moved(request):
        if request.url.host == "other.example":
            return httpx2.Response(200, json=_cost("1"))
        return httpx2.Response(307, headers={"Location": "https://other.example/cost"})

    http = real(transport=httpx2.MockTransport(moved), follow_redirects=False)
    sdk = real_sdk(api_key=ADMIN_KEY, max_retries=0, http_client=http)
    with pytest.raises(balances.BalanceError, match="307"):
        balances.read_anthropic_costs(WITH_ADMIN, datetime(2027, 1, 15, tzinfo=UTC), sdk)


def test_a_connection_test_that_works_ends_the_wait(db):
    assert not balances.snapshot(db, SETTINGS, _reply(_info(), status=401))
    assert not balances.snapshot(db, SETTINGS, _reply(_info()))
    balances.read_soon(db, "azure_speech")
    assert not balances.snapshot(db, SETTINGS, _reply(_info()))
    balances.read_soon(db, "deepseek")
    assert balances.snapshot(db, SETTINGS, _reply(_info()))

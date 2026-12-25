"""Balance readings: stored append-only, at most hourly, and a failure keeps the last one."""

import logging
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from speaking_reviewer import balances
from speaking_reviewer.config import Settings
from speaking_reviewer.models import ProviderBalance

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


def test_only_one_worker_reads_at_a_time(db):
    other = balances.get_session()
    try:
        holder = next(other)
        assert holder.scalar(select(func.pg_try_advisory_xact_lock(balances.LOCK)))
        assert not balances.snapshot(db, SETTINGS, _reply(_info()))
        holder.rollback()
        assert balances.snapshot(db, SETTINGS, _reply(_info()))
    finally:
        other.close()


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
        if len(calls) == 2:
            stop.set()
        raise RuntimeError("database down")

    monkeypatch.setattr(balances, "snapshot", fail)
    monkeypatch.setattr(balances, "CHECK_SECONDS", 0)
    balances.keep_reading(stop)
    assert len(calls) == 2

"""Prepaid balances, read from the provider about once an hour and kept append-only, for the panel's wallets.

Only DeepSeek documents a balance endpoint. Anthropic documents none (its cost report needs a separate Admin key and
runs hours late) and Azure is postpaid, so for those two the panel relies on the balance the owner types.
"""

import logging
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ProviderBalance

log = logging.getLogger(__name__)

EVERY = timedelta(hours=1)
CHECK_SECONDS = 300.0
LOCK = 7_314_001  # any fixed number: one worker reads at a time


class BalanceError(Exception):
    """The reading failed. The message never holds a key or the provider's own text."""


def _amount(value) -> str:
    """A decimal string as the provider wrote it; anything else is refused."""
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError("amount")
    if not Decimal(value).is_finite():
        raise ValueError("amount")
    return value


def read_deepseek(s: Settings, transport: httpx.BaseTransport | None = None) -> list[dict[str, str]]:
    """GET /user/balance (https://api-docs.deepseek.com/api/get-user-balance): one entry per currency."""
    url = s.deepseek_base_url.rstrip("/") + "/user/balance"
    try:
        with httpx.Client(timeout=10.0, transport=transport) as http:
            resp = http.get(url, headers={"Authorization": f"Bearer {s.deepseek_api_key}"})
        if resp.status_code != 200:
            raise BalanceError(f"HTTP {resp.status_code}")
        found = [
            {
                "currency": {"USD": "USD", "CNY": "CNY"}[b["currency"]],
                "total": _amount(b["total_balance"]),
                "granted": _amount(b["granted_balance"]),
                "topped_up": _amount(b["topped_up_balance"]),
            }
            for b in resp.json()["balance_infos"]
        ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        raise BalanceError(type(exc).__name__) from None
    if not found:
        raise BalanceError("no balance in the reply")
    return found


def snapshot(db: Session, s: Settings, transport: httpx.BaseTransport | None = None) -> bool:
    """Store a new reading when the last one is an hour old. A failure stores nothing: the last reading stays."""
    if not s.deepseek_api_key:
        return False
    try:
        if not db.scalar(select(func.pg_try_advisory_xact_lock(LOCK))):
            return False  # another worker is reading
        last = db.scalar(select(func.max(ProviderBalance.read_at)).where(ProviderBalance.provider == "deepseek"))
        now = datetime.now(UTC)
        if last is not None and last > now - EVERY:
            return False
        for entry in read_deepseek(s, transport):
            db.add(ProviderBalance(provider="deepseek", read_at=now, **entry))
        db.commit()
        return True
    except BalanceError as exc:
        log.warning("balances: could not read deepseek (%s)", exc)
        return False
    finally:
        db.rollback()  # releases the lock; nothing to undo after a commit


def latest(db: Session) -> dict[str, ProviderBalance]:
    """The newest reading per provider. With several currencies: the one that holds money, dollars first."""
    newest = (
        select(ProviderBalance.provider, func.max(ProviderBalance.read_at).label("read_at"))
        .group_by(ProviderBalance.provider)
        .subquery()
    )
    rows = db.scalars(
        select(ProviderBalance).join(
            newest,
            (ProviderBalance.provider == newest.c.provider) & (ProviderBalance.read_at == newest.c.read_at),
        )
    )
    best: dict[str, ProviderBalance] = {}
    for row in sorted(rows, key=lambda r: (Decimal(r.total) == 0, r.currency != "USD")):
        best.setdefault(row.provider, row)
    return best


def keep_reading(stop: threading.Event) -> None:
    """The worker's background thread: apart from the jobs, so a slow provider never delays a student."""
    while not stop.is_set():
        sessions = get_session()
        try:
            snapshot(next(sessions), get_settings())
        except Exception as exc:
            log.warning("balances: %s", type(exc).__name__)
        finally:
            sessions.close()
        stop.wait(CHECK_SECONDS)

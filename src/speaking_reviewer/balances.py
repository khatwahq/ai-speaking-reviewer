"""What the providers themselves say about our money, kept append-only, for the panel's wallets.

Only DeepSeek documents a balance endpoint (read about once an hour). Anthropic documents none, so the panel relies on
the balance the owner types; with an Admin key we also read its cost report once a day, as a check of our own ledger.
Azure is postpaid: our ledger only.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anthropic
import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.orm import Session

from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ProviderBalance, ProviderCostReport, ProviderReading

log = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
CHECK_SECONDS = 300.0
CALL_SECONDS = 15.0  # for one whole answer, however slowly it drips
MAX_ANSWER_BYTES = 65_536


class BalanceError(Exception):
    """The reading failed. The message never holds a key or the provider's own text."""

    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        seconds = int(retry_after) if re.fullmatch(r"[0-9]{1,9}", retry_after or "") else 0
        self.wait = min(max(HOUR, timedelta(seconds=seconds)), DAY)


def _amount(value) -> str:
    """A plain decimal string, without leading zeros; anything else (exponents, other digits, spaces) is refused."""
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]{1,15}(\.[0-9]{1,12})?", value):
        raise ValueError("amount")
    return format(Decimal(value), "f")


def read_deepseek(s: Settings, transport: httpx.BaseTransport | None = None) -> list[dict[str, str]]:
    """GET /user/balance (https://api-docs.deepseek.com/api/get-user-balance): one entry per currency."""
    url = s.deepseek_base_url.rstrip("/") + "/user/balance"
    headers = {"Authorization": f"Bearer {s.deepseek_api_key}"}
    deadline = time.monotonic() + CALL_SECONDS
    try:
        with (
            httpx.Client(timeout=10.0, transport=transport) as http,
            http.stream("GET", url, headers=headers) as resp,
        ):
            if resp.status_code != 200:
                raise BalanceError(f"HTTP {resp.status_code}", resp.headers.get("Retry-After"))
            body = b""
            for part in resp.iter_bytes():
                body += part
                if time.monotonic() > deadline or len(body) > MAX_ANSWER_BYTES:
                    raise BalanceError("answer too slow or too long")
        found = [
            {
                "currency": {"USD": "USD", "CNY": "CNY"}[b["currency"]],
                "total": _amount(b["total_balance"]),
                "granted": _amount(b["granted_balance"]),
                "topped_up": _amount(b["topped_up_balance"]),
            }
            for b in json.loads(body)["balance_infos"]
        ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise BalanceError(type(exc).__name__) from None
    if not found:
        raise BalanceError("no balance in the reply")
    return found


def read_anthropic_costs(s: Settings, now: datetime, sdk: anthropic.Anthropic | None = None) -> list[dict]:
    """The whole organization's cost (after discounts, before credits) for last month and this one, in UTC.

    Last month too, because its values can still change for about a week."""
    sdk = sdk or anthropic.Anthropic(
        api_key=s.anthropic_admin_key,
        timeout=30.0,
        max_retries=1,
        http_client=anthropic.DefaultHttpxClient(follow_redirects=False),  # another host's numbers are not ours
    )
    this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = (this - DAY).replace(day=1)
    out = []
    try:
        for start, end in ((last, this), (this, now)):
            if end - start < HOUR:
                continue  # both ends are rounded down to the hour: an empty range
            page = sdk.beta.organization.analytics.cost.list(starting_at=start, ending_at=end)
            if page.data_refreshed_at is None:
                continue  # no data for this month yet, which is not the same as zero
            rows = list(page)
            if any(row.cost.currency != "USD" for row in rows):
                raise ValueError("currency")
            cents = sum((Decimal(_amount(row.cost.amount)) for row in rows), Decimal(0))
            out.append({"month": start.date(), "amount_cents": str(cents), "data_until": page.data_refreshed_at})
    except anthropic.APIStatusError as exc:
        raise BalanceError(f"HTTP {exc.status_code}", exc.response.headers.get("Retry-After")) from None
    except (anthropic.AnthropicError, AttributeError, TypeError, ValueError) as exc:
        raise BalanceError(type(exc).__name__) from None
    return out


def _claim(db: Session, name: str, now: datetime, every: timedelta) -> bool:
    """True for one worker only, when the reading is due. Committed before the call, so nothing is held during it."""
    due = or_(ProviderReading.next_try_at <= now, ProviderReading.next_try_at > now + 2 * DAY)  # a clock that was wrong
    claimed = db.scalar(
        insert(ProviderReading)
        .values(name=name, next_try_at=now + every)
        .on_conflict_do_update(index_elements=[ProviderReading.name], set_={"next_try_at": now + every}, where=due)
        .returning(ProviderReading.name)
    )
    db.commit()
    return claimed is not None


def _read(db: Session, name: str, every: timedelta, fetch: Callable[[datetime], list]) -> bool:
    """Store a new reading when it is due. A failure stores nothing (the last reading stays) and all workers wait."""
    now = datetime.now(UTC)
    if not _claim(db, name, now, every):
        return False
    try:
        rows = fetch(now)
    except BalanceError as exc:
        log.warning("balances: could not read %s (%s)", name, exc)
        db.execute(update(ProviderReading).where(ProviderReading.name == name).values(next_try_at=now + exc.wait))
        db.commit()
        return False
    db.add_all(rows)
    db.commit()
    return True


def read_soon(db: Session, provider: str) -> None:
    """After a connection test that worked: read this provider at the next check, not when the last wait ends."""
    names = {"deepseek": "deepseek balance", "anthropic": "anthropic costs"}
    if provider in names:
        now = datetime.now(UTC)
        db.execute(update(ProviderReading).where(ProviderReading.name == names[provider]).values(next_try_at=now))
        db.commit()


def snapshot(db: Session, s: Settings, transport: httpx.BaseTransport | None = None) -> bool:
    if not s.deepseek_api_key:
        return False

    def fetch(now: datetime) -> list[ProviderBalance]:
        return [ProviderBalance(provider="deepseek", read_at=now, **b) for b in read_deepseek(s, transport)]

    return _read(db, "deepseek balance", HOUR, fetch)


def snapshot_costs(db: Session, s: Settings, sdk: anthropic.Anthropic | None = None) -> bool:
    if not s.anthropic_admin_key:
        return False

    def fetch(now: datetime) -> list[ProviderCostReport]:
        found = read_anthropic_costs(s, now, sdk)
        return [ProviderCostReport(provider="anthropic", currency="USD", read_at=now, **c) for c in found]

    return _read(db, "anthropic costs", DAY, fetch)


def latest(db: Session) -> dict[str, ProviderBalance]:
    """The newest reading per provider. With several currencies: the one that holds money, dollars first."""
    newest = (
        select(ProviderBalance.provider, func.max(ProviderBalance.read_at).label("read_at"))
        .where(ProviderBalance.read_at <= func.now())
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


def latest_costs(db: Session, months: int = 2) -> list[ProviderCostReport]:
    """The newest reading of each of the last months, newest month first."""
    rows = db.scalars(
        select(ProviderCostReport)
        .where(ProviderCostReport.read_at <= func.now())
        .ext(distinct_on(ProviderCostReport.month))
        .order_by(ProviderCostReport.month.desc(), ProviderCostReport.read_at.desc())
        .limit(months)
    )
    return list(rows)


def keep_reading(stop: threading.Event) -> None:
    """The worker's background thread: apart from the jobs, so a slow provider never delays a student."""
    while not stop.is_set():
        for read in (snapshot, snapshot_costs):  # one that fails does not stop the other
            sessions = get_session()
            try:
                read(next(sessions), get_settings())
            except Exception as exc:
                log.warning("balances: %s", type(exc).__name__)
            finally:
                sessions.close()
        stop.wait(CHECK_SECONDS)

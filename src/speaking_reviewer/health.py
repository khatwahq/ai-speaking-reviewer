"""When each outside provider last worked or failed, for the Control Plane's Providers tab.

Codes are a fixed set (never the provider's own text): timeout, network, auth, no_credit, not_found, rate_limited,
server_error, rejected, bad_reply, refused, error.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects.postgresql import insert

from speaking_reviewer.db import get_session
from speaking_reviewer.models import ProviderHealth

log = logging.getLogger(__name__)

TEST_EVERY = timedelta(minutes=1)

Observer = Callable[[str, str | None], None]  # (provider id, error code or None when it worked)


def http_code(status: int) -> str:
    if status >= 500:
        return "server_error"
    return {401: "auth", 403: "auth", 402: "no_credit", 404: "not_found", 429: "rate_limited"}.get(status, "rejected")


def ignore(provider: str, code: str | None) -> None:
    """The default observer: record nothing."""


def record(provider: str, code: str | None) -> None:
    """Note one real call's outcome in its own short transaction. Never raises: it must not cost a student a result."""
    now = datetime.now(UTC)
    values = {"last_ok_at": now} if code is None else {"last_error_at": now, "last_error_code": code}
    sessions = get_session()
    try:
        db = next(sessions)
        db.execute(
            insert(ProviderHealth)
            .values(provider=provider, **values)
            .on_conflict_do_update(index_elements=[ProviderHealth.provider], set_=values)
        )
        db.commit()
    except Exception as exc:
        log.warning("health: could not record %s (%s)", provider, type(exc).__name__)
    finally:
        sessions.close()


def claim_test(db, provider: str) -> bool:
    """True when a connection test may run now; at most one a minute per provider, also across API processes."""
    now = datetime.now(UTC)
    claimed = db.scalar(
        insert(ProviderHealth)
        .values(provider=provider, last_test_at=now)
        .on_conflict_do_update(
            index_elements=[ProviderHealth.provider],
            set_={"last_test_at": now},
            where=ProviderHealth.last_test_at.is_(None) | (ProviderHealth.last_test_at <= now - TEST_EVERY),
        )
        .returning(ProviderHealth.provider)
    )
    db.commit()
    return claimed is not None

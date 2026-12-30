"""When each outside provider last worked or failed, for the Control Plane's Providers tab.

Codes are a fixed set (never the provider's own text): timeout, network, auth, no_credit, not_found, rate_limited,
server_error, rejected, bad_reply, refused, error.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert

from speaking_reviewer.db import get_session
from speaking_reviewer.models import ProviderHealth

log = logging.getLogger(__name__)

TEST_EVERY = timedelta(minutes=1)
MODEL_CHECKS = 5  # an hour, per provider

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
    values = {"last_error_at": now, "last_error_code": code}
    if code is None:
        values = {"last_ok_at": now, "throttled_since": None, "paused_until": None, "throttle_alerted_at": None}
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


PROBE = timedelta(seconds=60)
ALERT_EVERY = timedelta(minutes=30)


def pause_seconds(provider: str) -> float:
    """How long to stay away from a provider that answered 429; 0 = call it. When a pause ends, ONE caller of all
    workers gets 0 and tries; the others wait for its answer. Never raises."""
    now = datetime.now(UTC)
    sessions = get_session()
    try:
        db = next(sessions)
        row = db.get(ProviderHealth, provider)
        if row is None or row.throttled_since is None or row.paused_until is None:
            return 0
        tried = db.scalar(
            update(ProviderHealth)
            .where(ProviderHealth.provider == provider, ProviderHealth.paused_until <= now)
            .values(paused_until=now + PROBE)
            .returning(ProviderHealth.provider)
        )
        db.commit()
        if tried:
            return 0
        until = db.scalar(select(ProviderHealth.paused_until).where(ProviderHealth.provider == provider))
        return max((until - now).total_seconds(), 1) if until else 0
    except Exception as exc:
        log.warning("health: could not read the pause of %s (%s)", provider, type(exc).__name__)
        return 0
    finally:
        sessions.close()


def start_pause(provider: str, seconds: float) -> None:
    """The provider answered 429: nobody calls it for this long. Tells a human every 30 minutes. Never raises."""
    now = datetime.now(UTC)
    sessions = get_session()
    try:
        db = next(sessions)
        db.execute(insert(ProviderHealth).values(provider=provider).on_conflict_do_nothing())
        row = db.get(ProviderHealth, provider, with_for_update=True)
        since = row.throttled_since or now
        row.throttled_since, row.paused_until = since, now + timedelta(seconds=seconds)
        alert = now - (row.throttle_alerted_at or since) >= ALERT_EVERY
        if alert:
            row.throttle_alerted_at = now
        db.commit()
        if alert:
            minutes = (now - since).total_seconds() / 60
            log.critical("OPS_ALERT %s has answered 429 for %.0f minutes: recordings are waiting", provider, minutes)
    except Exception as exc:
        log.warning("health: could not pause %s (%s)", provider, type(exc).__name__)
    finally:
        sessions.close()


def end_pause(provider: str) -> None:
    """The provider answered something else than 429 (an error too): it takes calls again. Never raises."""
    sessions = get_session()
    try:
        db = next(sessions)
        db.execute(
            update(ProviderHealth)
            .where(ProviderHealth.provider == provider, ProviderHealth.throttled_since.is_not(None))
            .values(throttled_since=None, paused_until=None, throttle_alerted_at=None)
        )
        db.commit()
    except Exception as exc:
        log.warning("health: could not end the pause of %s (%s)", provider, type(exc).__name__)
    finally:
        sessions.close()


@dataclass(frozen=True)
class Pause:
    """How the pipeline asks for, starts and ends a pause; the default knows none."""

    seconds: Callable[[str], float] = lambda _: 0
    start: Callable[[str, float], None] = lambda *_: None
    end: Callable[[str], None] = lambda _: None


NO_PAUSE = Pause()
SHARED_PAUSE = Pause(pause_seconds, start_pause, end_pause)


def claim_model_check(db, provider: str) -> bool:
    """True when the panel may try a new model now: at most 5 tries an hour per provider, over all API processes."""
    now = datetime.now(UTC)
    over = ProviderHealth.model_checks_from.is_(None) | (ProviderHealth.model_checks_from <= now - timedelta(hours=1))
    claimed = db.scalar(
        insert(ProviderHealth)
        .values(provider=provider, model_checks_from=now, model_checks=1)
        .on_conflict_do_update(
            index_elements=[ProviderHealth.provider],
            set_={
                "model_checks_from": case((over, now), else_=ProviderHealth.model_checks_from),
                "model_checks": case((over, 1), else_=ProviderHealth.model_checks + 1),
            },
            where=over | (ProviderHealth.model_checks < MODEL_CHECKS),
        )
        .returning(ProviderHealth.provider)
    )
    db.commit()
    return claimed is not None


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

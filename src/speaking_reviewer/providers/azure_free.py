"""Azure's free tier (F0): one call at a time over all workers, up to a monthly guard, then S0 or wait.

Documented by Microsoft (25 Dec 2026): 5 free audio hours a month, 1 concurrent request, neither adjustable. NOT
documented: when the month starts again (we count the UTC calendar month), what an exhausted quota answers, and whether
pronunciation assessment works on F0. So the minutes are reserved BEFORE each call, the guard sits below the allowance,
and any refusal that may mean "quota" makes the recording wait (or go to S0): it never fails an attempt.
"""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from speaking_reviewer import health
from speaking_reviewer.db import get_session
from speaking_reviewer.models import AzureFreeUsage
from speaking_reviewer.providers.audio import AudioError, prepare_audio
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.base import AssessmentResult, ProviderError, ProviderWaitError

log = logging.getLogger(__name__)

MS_PER_MIN = 60_000
LOCK = 7_314_002  # any fixed number: whoever holds it is the one free call in flight
LOCK_WAIT_SECONDS = 30  # with the call itself this stays under the worker's 120 s healthcheck
PING_MS = 1000
REFUSED = ("rate_limited", "auth", "no_credit")  # Azure did no work: the minutes are given back
HEALTH = "azure_free"  # F0's own row in provider_health: with "auto", S0 hides its errors from the main one
REST_SECONDS = 600.0  # "auto": after a refusal, leave F0 alone this long instead of asking it before every attempt


def month_start(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def used_ms(db: Session, now: datetime | None = None) -> int:
    start = month_start(now)
    end = month_start(start + timedelta(days=32))
    q = select(func.coalesce(func.sum(AzureFreeUsage.ms), 0))
    return int(db.scalar(q.where(AzureFreeUsage.created_at >= start, AzureFreeUsage.created_at < end)))


def throttled_24h(db: Session, now: datetime | None = None) -> int:
    since = (now or datetime.now(UTC)) - timedelta(hours=24)
    q = select(func.count()).where(AzureFreeUsage.kind == "throttled", AzureFreeUsage.created_at >= since)
    return int(db.scalar(q))


@contextmanager
def _session() -> Iterator[Session]:
    sessions = get_session()
    try:
        yield next(sessions)
    finally:
        sessions.close()


def _note(kind: str, ms: int, at: datetime) -> None:
    with _session() as db:
        db.add(AzureFreeUsage(kind=kind, ms=ms, created_at=at))
        db.commit()


class AzureFreeTier:
    """`paid` is the S0 provider for tier "auto"; None = tier "F0": wait when the free tier cannot take the call."""

    name = "azure"

    def __init__(self, free: AzurePronunciationProvider, paid: AzurePronunciationProvider | None, guard_ms: int):
        self.free, self.paid, self.guard_ms = free, paid, guard_ms
        self._rest_until = 0.0
        self._tier: str | None = None

    def assess(
        self, audio: bytes, audio_format: str, reference_text: str, language: str, *, prosody: bool = False
    ) -> AssessmentResult:
        def call(provider: AzurePronunciationProvider) -> AssessmentResult:
            return provider.assess(audio, audio_format, reference_text, language, prosody=prosody)

        try:
            _, ms = prepare_audio(audio)
        except AudioError:
            return call(self.free)  # it refuses the recording by itself, before any request
        return self._run(ms, call, lambda result: replace(result, raw_cost_micro_usd=0))

    def ping(self) -> int:
        """One second of silence through the tier in use. Returns its cost."""
        return self._run(PING_MS, lambda provider: provider.ping(), lambda _: 0)

    def _run[T](self, ms: int, call: Callable[[AzurePronunciationProvider], T], free_of_charge: Callable[[T], T]) -> T:
        if self.paid is not None and time.monotonic() < self._rest_until:
            return call(self.paid)
        try:
            result = free_of_charge(self._free_call(ms, call))
        except ProviderWaitError:
            if self.paid is None:
                raise
            self._using("S0")
            return call(self.paid)
        self._using("F0")
        return result

    def _free_call[T](self, ms: int, call: Callable[[AzurePronunciationProvider], T]) -> T:
        with _session() as holder:
            # Held by this open transaction for the whole call. A worker that dies loses its connection and the lock.
            try:
                holder.execute(text(f"SET LOCAL lock_timeout = '{LOCK_WAIT_SECONDS}s'"))
                holder.execute(select(func.pg_advisory_xact_lock(LOCK)))
            except OperationalError:
                raise ProviderWaitError("azure free tier is busy", delay_seconds=5) from None
            now = datetime.now(UTC)
            if used_ms(holder, now) + ms > self.guard_ms:
                raise ProviderWaitError("azure free minutes are used up for this month", delay_seconds=300)
            _note("reserved", ms, now)  # its own transaction: it stays even if this process dies during the call
            try:
                result = call(self.free)
                health.record(HEALTH, None)
                return result
            except ProviderError as exc:
                if exc.code is not None:
                    health.record(HEALTH, exc.code)
                exc.cost_micro_usd = 0  # free, whatever it was
                if exc.code not in REFUSED:
                    raise
                # The same time as the reservation, so that it is given back to the same month.
                _note("throttled" if exc.code == "rate_limited" else "refused", -ms, now)
                self._rest_until = time.monotonic() + REST_SECONDS
                delay = exc.delay_seconds if isinstance(exc, ProviderWaitError) else 300
                raise ProviderWaitError(f"azure free tier refused the call: {exc}", exc.code, delay) from None

    def _using(self, tier: str) -> None:
        if tier != self._tier:
            log.warning("azure: now using tier %s (was %s)", tier, self._tier or "not started")
            self._tier = tier

"""Quota checks and the idempotent usage ledger.

Rules: one charge per assessed attempt (idempotency key), a teacher's recording included; a provider failure never
reaches `charge`, and a retry of the same attempt reuses its key, so nothing is charged twice. Limits are hard for NEW
attempts (`check`, preflight); `charge` of an already-assessed attempt always records, flagging `over_limit` when it
crosses a limit.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from speaking_reviewer.cycle import cycle_start
from speaking_reviewer.models import (
    Assessment,
    AssessmentStatus,
    ExtraRequest,
    ExtraStatus,
    MinuteGrant,
    Reference,
    StudentExtra,
    StudentLimit,
    Tenant,
    TenantStatus,
    UsageEntry,
)

# An attempt still in the queue has no measured duration yet, so preflight reserves the longest recording for it.
RESERVED_MS_PER_JOB = 30_000


class QuotaError(Exception):
    code = "quota"


class TenantQuotaExceeded(QuotaError):
    code = "tenant_quota_exceeded"


class StudentQuotaExceeded(QuotaError):
    code = "student_quota_exceeded"


class TenantSuspended(QuotaError):
    code = "tenant_suspended"


@dataclass(frozen=True)
class Standing:
    cycle_start: date
    tenant_limit_ms: int
    tenant_used_ms: int
    student_limit_ms: int | None = None
    student_used_ms: int | None = None
    student_extra_ms: int | None = None  # already included in student_limit_ms

    @property
    def tenant_remaining_ms(self) -> int:
        return max(self.tenant_limit_ms - self.tenant_used_ms, 0)

    @property
    def student_remaining_ms(self) -> int | None:
        if self.student_limit_ms is None or self.student_used_ms is None:
            return None
        return max(self.student_limit_ms - self.student_used_ms, 0)


def _today() -> date:
    return datetime.now(UTC).date()


def standing(db: Session, tenant: Tenant, student_ref: str | None = None, today: date | None = None) -> Standing:
    start = cycle_start(today or _today(), tenant.cycle_day)
    extra = db.scalar(
        select(func.coalesce(func.sum(ExtraRequest.ms), 0)).where(
            ExtraRequest.tenant_id == tenant.id,
            ExtraRequest.status == ExtraStatus.APPROVED,
            ExtraRequest.cycle_start == start,
        )
    )
    granted = db.scalar(
        select(func.coalesce(func.sum(MinuteGrant.ms), 0)).where(
            MinuteGrant.tenant_id == tenant.id, MinuteGrant.cycle_start == start
        )
    )
    used = db.scalar(
        select(func.coalesce(func.sum(UsageEntry.billed_ms), 0)).where(
            UsageEntry.tenant_id == tenant.id, UsageEntry.cycle_start == start
        )
    )
    s_limit = s_used = s_extra = None
    if student_ref is not None:
        override = db.scalar(
            select(StudentLimit.limit_ms).where(
                StudentLimit.tenant_id == tenant.id, StudentLimit.student_ref == student_ref
            )
        )
        s_extra = db.scalar(
            select(StudentExtra.extra_ms).where(
                StudentExtra.tenant_id == tenant.id,
                StudentExtra.student_ref == student_ref,
                StudentExtra.cycle_start == start,
            )
        )
        s_extra = s_extra or 0
        s_limit = (override if override is not None else tenant.default_student_ms) + s_extra
        s_used = db.scalar(
            select(func.coalesce(func.sum(UsageEntry.billed_ms), 0)).where(
                UsageEntry.tenant_id == tenant.id,
                UsageEntry.cycle_start == start,
                UsageEntry.student_ref == student_ref,
            )
        )
    return Standing(start, tenant.pool_ms + extra + granted, used, s_limit, s_used, s_extra)


def student_standings(
    db: Session, tenant: Tenant, student_refs: list[str], today: date | None = None
) -> tuple[Standing, dict[str, Standing]]:
    """The tenant's standing plus each student's, with a fixed number of queries however many students."""
    whole = standing(db, tenant, today=today)
    overrides = dict(
        db.execute(
            select(StudentLimit.student_ref, StudentLimit.limit_ms).where(
                StudentLimit.tenant_id == tenant.id, StudentLimit.student_ref.in_(student_refs)
            )
        ).all()
    )
    extras = dict(
        db.execute(
            select(StudentExtra.student_ref, StudentExtra.extra_ms).where(
                StudentExtra.tenant_id == tenant.id,
                StudentExtra.cycle_start == whole.cycle_start,
                StudentExtra.student_ref.in_(student_refs),
            )
        ).all()
    )
    used = dict(
        db.execute(
            select(UsageEntry.student_ref, func.sum(UsageEntry.billed_ms))
            .where(
                UsageEntry.tenant_id == tenant.id,
                UsageEntry.cycle_start == whole.cycle_start,
                UsageEntry.student_ref.in_(student_refs),
            )
            .group_by(UsageEntry.student_ref)
        ).all()
    )
    students = {
        ref: replace(
            whole,
            student_limit_ms=overrides.get(ref, tenant.default_student_ms) + extras.get(ref, 0),
            student_used_ms=int(used.get(ref, 0)),
            student_extra_ms=extras.get(ref, 0),
        )
        for ref in student_refs
    }
    return whole, students


def reserved(db: Session, tenant_id: uuid.UUID, student_ref: str | None) -> tuple[int, int]:
    """Milliseconds held by queued/processing recordings: (whole tenant, this student)."""
    open_jobs = (AssessmentStatus.QUEUED, AssessmentStatus.PROCESSING)
    total, student = db.execute(
        select(func.count(), func.count().filter(Assessment.student_ref == student_ref)).where(
            Assessment.tenant_id == tenant_id,
            Assessment.status.in_(open_jobs),
        )
    ).one()
    total += db.scalar(select(func.count()).where(Reference.tenant_id == tenant_id, Reference.status.in_(open_jobs)))
    return total * RESERVED_MS_PER_JOB, student * RESERVED_MS_PER_JOB


def check(
    db: Session, tenant: Tenant, student_ref: str | None, requested_ms: int, today: date | None = None
) -> Standing:
    """Raise if the attempt would not fit. Used before the provider call (preflight) only.

    `student_ref` None: a teacher's recording, for which only the tenant's pool counts.

    In-flight attempts count as used, so a burst cannot all pass. The caller must hold the tenant row lock until the new
    job is committed, or concurrent submissions do not see each other.
    """
    if tenant.status != TenantStatus.ACTIVE:
        raise TenantSuspended
    st = standing(db, tenant, student_ref, today)
    tenant_reserved, student_reserved = reserved(db, tenant.id, student_ref)
    if st.tenant_used_ms + tenant_reserved + requested_ms > st.tenant_limit_ms:
        raise TenantQuotaExceeded
    if st.student_remaining_ms is not None and student_reserved + requested_ms > st.student_remaining_ms:
        raise StudentQuotaExceeded
    return st


@dataclass(frozen=True)
class Measurements:
    provider: str = ""
    deepseek_tokens_cached: int = 0
    deepseek_tokens_uncached: int = 0
    deepseek_tokens_out: int = 0
    cost_micro_usd: int = 0
    storage_bytes: int = 0
    feedback_provider: str = ""
    feedback_tokens_in: int = 0
    feedback_tokens_cached: int = 0
    feedback_tokens_out: int = 0
    speech_cost_micro_usd: int | None = None  # None = not split
    feedback_cost_micro_usd: int | None = None
    prosody_used: bool = False
    feedback_model: str | None = None
    settings_version: int | None = None


def charge(
    db: Session,
    tenant_id: uuid.UUID,
    student_ref: str | None,
    idempotency_key: str,
    billed_ms: int,
    measurements: Measurements | None = None,
    today: date | None = None,
    commit: bool = True,
) -> tuple[UsageEntry, bool]:
    """Record the charge for one assessed attempt. Returns (entry, created); created=False on a repeat key.

    `student_ref` None: a teacher's recording, charged to the tenant's pool only.

    Locks the tenant row, so concurrent charges for one tenant are serialised and the hard limit cannot be overrun.
    With commit=False the entry is only flushed: the caller commits it with its own writes (keeping the lock).
    """
    if billed_ms <= 0:
        raise ValueError("billed_ms must be positive")
    tenant = db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
    if tenant is None:
        raise LookupError("tenant")
    existing = db.scalar(
        select(UsageEntry).where(UsageEntry.tenant_id == tenant_id, UsageEntry.idempotency_key == idempotency_key)
    )
    if existing is not None:
        if commit:
            db.rollback()  # release the lock; nothing to write
        return existing, False
    # No limit check here: an attempt that passed preflight and was assessed is always recorded (the provider cost
    # is spent and the student got a result). Usage past a limit is flagged for reporting; `check` blocks the next one.
    st = standing(db, tenant, student_ref, today)
    over = st.tenant_used_ms + billed_ms > st.tenant_limit_ms or (
        st.student_remaining_ms is not None and billed_ms > st.student_remaining_ms
    )
    m = measurements or Measurements()
    entry = UsageEntry(
        tenant_id=tenant_id,
        kind="attempt" if student_ref is not None else "reference",
        student_ref=student_ref,
        idempotency_key=idempotency_key,
        cycle_start=st.cycle_start,
        billed_ms=billed_ms,
        over_limit=over,
        pool_ms=tenant.pool_ms,
        provider=m.provider,
        deepseek_tokens_cached=m.deepseek_tokens_cached,
        deepseek_tokens_uncached=m.deepseek_tokens_uncached,
        deepseek_tokens_out=m.deepseek_tokens_out,
        cost_micro_usd=m.cost_micro_usd,
        storage_bytes=m.storage_bytes,
        feedback_provider=m.feedback_provider,
        feedback_tokens_in=m.feedback_tokens_in,
        feedback_tokens_cached=m.feedback_tokens_cached,
        feedback_tokens_out=m.feedback_tokens_out,
        speech_cost_micro_usd=m.speech_cost_micro_usd,
        feedback_cost_micro_usd=m.feedback_cost_micro_usd,
        prosody_used=m.prosody_used,
        feedback_model=m.feedback_model,
        settings_version=m.settings_version,
    )
    db.add(entry)
    if not commit:  # the tenant lock rules out a concurrent writer of this key
        db.flush()
        return entry, True
    try:
        db.commit()
    except IntegrityError:  # lost a race on the unique key: the other writer's charge stands
        db.rollback()
        existing = db.scalar(
            select(UsageEntry).where(UsageEntry.tenant_id == tenant_id, UsageEntry.idempotency_key == idempotency_key)
        )
        if existing is None:  # pragma: no cover
            raise
        return existing, False
    return entry, True

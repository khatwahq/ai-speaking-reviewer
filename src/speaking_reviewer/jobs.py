"""The job queue on Postgres: claim with FOR UPDATE SKIP LOCKED, retry with backoff, give up after MAX_RUNS.

A worker that dies mid-job leaves status=processing; the lease expiry makes the job claimable again, until MAX_RUNS
claims are used up (then it fails, so audio that kills its worker cannot loop). Claims refused by the provider for our
own credentials (PipelineBlocked) are not counted, so a key outage fails nothing. `runs` identifies the claim: an
outcome is written only while the job is still processing under the same claim, so a late worker's result is dropped.
A failed or retried job never touches the ledger: the charge (idempotent, keyed by the attempt id) is committed in one
transaction with the successful result.

Teachers' recordings (Reference) are a second queue under the same rules: one is claimed only while no student's
recording is due, and both queues share the one limit of recordings being marked.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.orm import Session

from speaking_reviewer import ledger, uncharged
from speaking_reviewer.models import Assessment, AssessmentStatus, Reference

log = logging.getLogger(__name__)

MAX_RUNS = 5
LEASE = timedelta(minutes=5)
CLAIM_LOCK = 7_314_003  # any fixed number of our own (azure_free.py has another)
BACKOFF = (timedelta(seconds=10), timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10))


class PipelineTransient(Exception):
    pass


class PipelinePermanent(Exception):
    pass


class PipelineNoSpeech(PipelinePermanent):
    pass


class PipelineBlocked(PipelineTransient):
    """Not the attempt's fault (rejected provider key, free minutes used up): retry until it works, without using up
    MAX_RUNS."""

    def __init__(self, message: str = "", delay: timedelta | None = None) -> None:
        super().__init__(message)
        self.delay = delay or BLOCKED_DELAY


BLOCKED_DELAY = timedelta(minutes=5)


@dataclass(frozen=True)
class Outcome:
    result: dict[str, Any]
    billed_ms: int
    measurements: ledger.Measurements


Job = Assessment | Reference
Pipeline = Callable[[Any], Outcome]  # given a Job of the queue it serves


def _now() -> datetime:
    return datetime.now(UTC)


def _full(db: Session, limit: int, now: datetime) -> bool:
    """Are `limit` recordings being marked? The lock lasts until the claim is committed, so two workers never both take
    the last place. A dead worker's place is free again when its lease ends."""
    db.execute(select(func.pg_advisory_xact_lock(CLAIM_LOCK)))
    busy = 0
    for model in (Assessment, Reference):
        held = (model.status == AssessmentStatus.PROCESSING) & (model.locked_at >= now - LEASE)
        busy += db.scalar(select(func.count()).where(held))
    return busy >= limit


def _due(model: type[Job], now: datetime):
    return or_(
        (model.status == AssessmentStatus.QUEUED) & (model.next_run_at <= now),
        (model.status == AssessmentStatus.PROCESSING) & (model.locked_at < now - LEASE),
    )


def claim_next[J: Job](
    db: Session, now: datetime | None = None, limit: int | None = None, model: type[J] = Assessment
) -> J | None:
    now = now or _now()
    while True:
        if limit is not None and _full(db, limit, now):
            db.rollback()
            return None
        if model is Reference and db.scalar(select(exists().where(_due(Assessment, now)))):  # students go first
            db.rollback()
            return None
        job = db.scalar(
            select(model)
            .where(_due(model, now))
            .order_by(model.next_run_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if job is None:
            db.rollback()
            return None
        if (
            job.runs - job.free_runs >= MAX_RUNS
        ):  # its worker died on the last allowed run: give up and look at the next job
            job.status = AssessmentStatus.FAILED
            job.error = "worker lease expired on the last run"
            job.locked_at = None
            job.completed_at = now
            db.commit()
            continue
        job.status = AssessmentStatus.PROCESSING
        job.locked_at = now
        job.runs += 1
        db.commit()
        return job


def run_once(
    db: Session,
    pipeline: Pipeline,
    now: datetime | None = None,
    limit: int | None = None,
    model: type[Job] = Assessment,
) -> bool:
    """Process one job. Returns False when the queue is empty or `limit` jobs are already being processed."""
    job = claim_next(db, now, limit, model)
    if job is None:
        return False
    job_id, claimed, counted = job.id, job.runs, job.runs - job.free_runs
    try:
        outcome = pipeline(job)
    except PipelineBlocked as exc:
        _finalize(
            db,
            model,
            job_id,
            claimed,
            status=AssessmentStatus.QUEUED,
            error=str(exc)[:500],
            free_runs=model.free_runs + 1,
            waiting=True,
            next_run_at=(now or _now()) + exc.delay,
        )
    except PipelineTransient as exc:
        _retry(db, model, job_id, claimed, counted, str(exc), now or _now())
    except PipelinePermanent as exc:
        _fail(db, model, job_id, claimed, str(exc), now or _now())
    except Exception as exc:  # unknown bug: treat as transient so a fix can still rescue the job, bounded by MAX_RUNS
        log.exception("%s %s: unexpected error", model.label, job_id)
        _retry(db, model, job_id, claimed, counted, f"{type(exc).__name__}", now or _now())
    else:
        _complete(db, job, claimed, counted, outcome, now or _now())
    return True


def _write(db: Session, model: type[Job], job_id: uuid.UUID, claimed: int, **values: Any) -> bool:
    """Update the job under claim number `claimed` (not committed); False if it was reclaimed or closed meanwhile."""
    done = db.execute(
        update(model)
        .where(
            model.id == job_id,
            model.runs == claimed,
            model.status == AssessmentStatus.PROCESSING,
        )
        .values(**{"locked_at": None, "waiting": False, **values})
    )
    if done.rowcount == 0:
        log.warning("%s %s: dropped the outcome of stale run %s", model.label, job_id, claimed)
    return done.rowcount > 0


def _finalize(db: Session, model: type[Job], job_id: uuid.UUID, claimed: int, **values: Any) -> None:
    _write(db, model, job_id, claimed, **values)
    db.commit()


def _complete(db: Session, job: Job, claimed: int, counted: int, outcome: Outcome, now: datetime) -> None:
    """Store the result and charge the attempt in one transaction: never one without the other."""
    model, job_id, tenant_id = type(job), job.id, job.tenant_id
    student_ref, ledger_key = job.student_ref, job.ledger_key
    charged = False
    try:
        if _write(
            db, model, job_id, claimed, status=AssessmentStatus.DONE, result=outcome.result, error="", completed_at=now
        ):
            _, charged = ledger.charge(
                db,
                tenant_id,
                student_ref,
                ledger_key,
                outcome.billed_ms,
                outcome.measurements,
                today=now.date(),
                commit=False,
            )
        db.commit()
        if not charged:
            _record_dropped(outcome.measurements)
    except Exception as exc:  # the ledger or the database failed: nothing was stored or charged (one transaction)
        try:
            db.rollback()
            stored = db.scalar(
                select(model.id).where(model.id == job_id, model.runs == claimed, model.status == AssessmentStatus.DONE)
            )
            db.rollback()
        except Exception as again:  # the database is gone: only the log can say what was paid, if it was not stored
            m = outcome.measurements
            log.error(
                "%s %s: the database failed while charging (%s, %s). If this run was not stored, %s micro-USD "
                "of %s and %s of %s are in no record; the lease returns the job to the queue",
                model.label,
                job_id,
                type(exc).__name__,
                type(again).__name__,
                m.speech_cost_micro_usd,
                m.provider,
                m.feedback_cost_micro_usd,
                m.feedback_provider,
            )
            return
        if stored:  # the commit went through and only its answer was lost
            log.warning("%s %s: stored, although the database reported %s", model.label, job_id, type(exc).__name__)
            if not charged:
                _record_dropped(outcome.measurements)
            return
        log.exception("%s %s: could not store the result and charge", model.label, job_id)
        _record_dropped(outcome.measurements)
        # Do not leave the job "processing" until the lease runs out: retry now, within MAX_RUNS. (A retry assesses the
        # recording again, so the provider is paid twice; the customer is not: the charge is idempotent.)
        _retry(db, model, job_id, claimed, counted, f"{type(exc).__name__} while charging", now)


def _record_dropped(m: ledger.Measurements) -> None:
    """The providers were paid for a result that no client is charged for."""
    uncharged.record(m.provider, "dropped_result", m.speech_cost_micro_usd or 0)
    uncharged.record(m.feedback_provider, "dropped_result", m.feedback_cost_micro_usd or 0)


def _retry(
    db: Session, model: type[Job], job_id: uuid.UUID, claimed: int, counted: int, error: str, now: datetime
) -> None:
    if counted >= MAX_RUNS:
        _fail(db, model, job_id, claimed, error, now)
        return
    _finalize(
        db,
        model,
        job_id,
        claimed,
        status=AssessmentStatus.QUEUED,
        error=error[:500],
        next_run_at=now + BACKOFF[min(counted - 1, len(BACKOFF) - 1)],
    )


def _fail(db: Session, model: type[Job], job_id: uuid.UUID, claimed: int, error: str, now: datetime) -> None:
    _finalize(db, model, job_id, claimed, status=AssessmentStatus.FAILED, error=error[:500], completed_at=now)

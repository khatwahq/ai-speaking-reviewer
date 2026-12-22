"""The job queue on Postgres: claim with FOR UPDATE SKIP LOCKED, retry with backoff, give up after MAX_RUNS.

A worker that dies mid-job leaves status=processing; the lease expiry makes the job claimable again. A failed or retried
job never touches the ledger: charging happens only after a successful assessment (see ledger.charge, idempotent).
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from speaking_reviewer.models import Assessment, AssessmentStatus

MAX_RUNS = 5
LEASE = timedelta(minutes=5)
BACKOFF = (timedelta(seconds=10), timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10))


class PipelineTransient(Exception):
    pass


class PipelinePermanent(Exception):
    pass


Pipeline = Callable[[Assessment], dict[str, Any]]


def _now() -> datetime:
    return datetime.now(UTC)


def claim_next(db: Session, now: datetime | None = None) -> Assessment | None:
    now = now or _now()
    job = db.scalar(
        select(Assessment)
        .where(
            or_(
                (Assessment.status == AssessmentStatus.QUEUED) & (Assessment.next_run_at <= now),
                (Assessment.status == AssessmentStatus.PROCESSING) & (Assessment.locked_at < now - LEASE),
            )
        )
        .order_by(Assessment.next_run_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job is None:
        db.rollback()
        return None
    job.status = AssessmentStatus.PROCESSING
    job.locked_at = now
    job.runs += 1
    db.commit()
    return job


def run_once(db: Session, pipeline: Pipeline, now: datetime | None = None) -> bool:
    """Process one job. Returns False when the queue is empty."""
    job = claim_next(db, now)
    if job is None:
        return False
    now = now or _now()
    try:
        result = pipeline(job)
    except PipelineTransient as exc:
        _retry(db, job, str(exc), now)
    except PipelinePermanent as exc:
        _fail(db, job, str(exc), now)
    except Exception as exc:  # unknown bug: treat as transient so a fix can still rescue the job, bounded by MAX_RUNS
        _retry(db, job, f"{type(exc).__name__}", now)
    else:
        job.status = AssessmentStatus.DONE
        job.result = result
        job.error = ""
        job.completed_at = now
        db.commit()
    return True


def _retry(db: Session, job: Assessment, error: str, now: datetime) -> None:
    job.error = error[:500]
    if job.runs >= MAX_RUNS:
        _fail(db, job, error, now)
        return
    job.status = AssessmentStatus.QUEUED
    job.locked_at = None
    job.next_run_at = now + BACKOFF[min(job.runs - 1, len(BACKOFF) - 1)]
    db.commit()


def _fail(db: Session, job: Assessment, error: str, now: datetime) -> None:
    job.status = AssessmentStatus.FAILED
    job.error = error[:500]
    job.locked_at = None
    job.completed_at = now
    db.commit()

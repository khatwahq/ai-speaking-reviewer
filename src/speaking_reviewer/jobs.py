"""The job queue on Postgres: claim with FOR UPDATE SKIP LOCKED, retry with backoff, give up after MAX_RUNS.

A worker that dies mid-job leaves status=processing; the lease expiry makes the job claimable again, until MAX_RUNS
claims are used up (then it fails, so audio that kills its worker cannot loop). `runs` identifies the claim: an outcome
is written only while the job is still processing under the same claim, so a late worker's result is dropped. A failed
or retried job never touches the ledger: charging happens only after a successful assessment (see ledger.charge,
idempotent).
"""

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from speaking_reviewer.models import Assessment, AssessmentStatus

log = logging.getLogger(__name__)

MAX_RUNS = 5
LEASE = timedelta(minutes=5)
BACKOFF = (timedelta(seconds=10), timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10))


class PipelineTransient(Exception):
    pass


class PipelinePermanent(Exception):
    pass


class PipelineAuthWait(PipelineTransient):
    """The provider rejected our credentials: wait for operations to fix the key. Does NOT consume MAX_RUNS, so a key
    outage cannot fail every queued attempt; the job just keeps being retried at AUTH_WAIT intervals."""


AUTH_WAIT = timedelta(minutes=5)


Pipeline = Callable[[Assessment], dict[str, Any]]


def _now() -> datetime:
    return datetime.now(UTC)


def claim_next(db: Session, now: datetime | None = None) -> Assessment | None:
    now = now or _now()
    while True:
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
            .execution_options(populate_existing=True)
        )
        if job is None:
            db.rollback()
            return None
        if job.runs >= MAX_RUNS:  # its worker died on the last allowed run: give up and look at the next job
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


def run_once(db: Session, pipeline: Pipeline, now: datetime | None = None) -> bool:
    """Process one job. Returns False when the queue is empty."""
    job = claim_next(db, now)
    if job is None:
        return False
    job_id, claimed = job.id, job.runs
    now = now or _now()
    try:
        result = pipeline(job)
    except PipelineAuthWait as exc:
        log.error("assessment %s: provider rejected our credentials; job kept waiting (%s)", job_id, exc)
        _finalize(
            db,
            job_id,
            claimed,
            status=AssessmentStatus.QUEUED,
            error="provider credentials rejected",
            next_run_at=now + AUTH_WAIT,
            runs=claimed - 1,  # give the run back (claim identity is only needed while the job is PROCESSING)
        )
    except PipelineTransient as exc:
        _retry(db, job_id, claimed, str(exc), now)
    except PipelinePermanent as exc:
        _fail(db, job_id, claimed, str(exc), now)
    except Exception as exc:  # unknown bug: treat as transient so a fix can still rescue the job, bounded by MAX_RUNS
        _retry(db, job_id, claimed, f"{type(exc).__name__}", now)
    else:
        _finalize(db, job_id, claimed, status=AssessmentStatus.DONE, result=result, error="", completed_at=now)
    return True


def _finalize(db: Session, job_id: uuid.UUID, claimed: int, **values: Any) -> None:
    """Write the outcome of claim number `claimed`; dropped if the job was reclaimed or closed in the meantime."""
    done = db.execute(
        update(Assessment)
        .where(
            Assessment.id == job_id,
            Assessment.runs == claimed,
            Assessment.status == AssessmentStatus.PROCESSING,
        )
        .values(locked_at=None, **values)
    )
    db.commit()
    if done.rowcount == 0:
        log.warning("assessment %s: dropped the outcome of stale run %s", job_id, claimed)


def _retry(db: Session, job_id: uuid.UUID, claimed: int, error: str, now: datetime) -> None:
    if claimed >= MAX_RUNS:
        _fail(db, job_id, claimed, error, now)
        return
    _finalize(
        db,
        job_id,
        claimed,
        status=AssessmentStatus.QUEUED,
        error=error[:500],
        next_run_at=now + BACKOFF[min(claimed - 1, len(BACKOFF) - 1)],
    )


def _fail(db: Session, job_id: uuid.UUID, claimed: int, error: str, now: datetime) -> None:
    _finalize(db, job_id, claimed, status=AssessmentStatus.FAILED, error=error[:500], completed_at=now)

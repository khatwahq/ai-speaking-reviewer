"""A teacher's recording of a text: when each word starts and ends (docs/PRONUNCIATION.md, section 1)."""

import hashlib
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger, word_times
from speaking_reviewer.api.assessments import Ref, _locale, read_recording
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.db import get_session
from speaking_reviewer.models import AssessmentStatus, Reference, Tenant
from speaking_reviewer.providers.audio import MAX_SECONDS, AudioError, AudioTooLong, duration_ms, prepare_audio
from speaking_reviewer.storage import get_storage

router = APIRouter(prefix="/v1", tags=["references"])
# A recording that fails for what is in it is paid by Khatwa, not by the client: so many an hour, then a pause. One that
# is not finished may still fail, so it takes a place too: otherwise a burst would pass before the first failure.
MAX_USELESS = 10
USELESS = ("no_speech", "does_not_match", word_times.NONE_PLACED)
USELESS_FOR = timedelta(hours=1)
OPEN_WAIT_SECONDS = 60  # nothing failed, but ten are being worked on


def _seconds_to_wait(db: Session, tenant_id: uuid.UUID) -> int:
    """0 when this client may send another recording now. Ask it under the tenant's lock."""
    now = datetime.now(UTC)
    mine = Reference.tenant_id == tenant_id
    unfinished = Reference.status.in_((AssessmentStatus.QUEUED, AssessmentStatus.PROCESSING))
    failed = select(Reference.completed_at).where(
        mine,
        Reference.status == AssessmentStatus.FAILED,
        Reference.error.in_(USELESS),
        Reference.completed_at > now - USELESS_FOR,
    )
    ends = [at + USELESS_FOR for at in db.scalars(failed.order_by(Reference.completed_at))]
    too_many = len(ends) + db.scalar(select(func.count()).where(mine, unfinished)) - MAX_USELESS
    if too_many < 0:
        return 0
    if too_many >= len(ends):  # the failures alone do not explain it: some must be finished first
        return OPEN_WAIT_SECONDS
    return max(math.ceil((ends[too_many] - now).total_seconds()), 1)


class WordTime(BaseModel):
    index: int  # 0-based: the pieces of reference_text between white space that have a letter or a digit
    word: str
    start_ms: int | None  # in the file that was sent; null: the word was not found
    end_ms: int | None


class ReferenceOut(BaseModel):
    id: uuid.UUID
    reference_id: str
    status: Literal["queued", "done", "failed"]
    locale: str
    duration_ms: int | None  # of the file that was sent
    words: list[WordTime]  # one per word of the text; without times until status is "done"
    error: Literal["", "no_speech", "does_not_match", "not_available"] = ""


def _out(r: Reference) -> ReferenceOut:
    error = ""
    if r.status == AssessmentStatus.FAILED:  # the row keeps the real reason for us
        error = r.error if r.error in ("no_speech", "does_not_match") else "not_available"
    status = "queued" if r.status == AssessmentStatus.PROCESSING else r.status.value
    if r.status == AssessmentStatus.DONE:
        words = r.result["words"]
    else:
        words = word_times.place(r.reference_text, (), 0, r.audio_ms)
    return ReferenceOut(
        id=r.id,
        reference_id=r.reference_id,
        status=status,
        locale=r.locale,
        duration_ms=r.audio_ms,
        words=words,
        error=error,
    )


@router.post(
    "/references",
    response_model=ReferenceOut,
    status_code=202,
    responses={
        409: {"description": "reference_id was already used with another text, locale or recording"},
        429: {"description": "tenant_quota_exceeded, or too_many_references"},
    },
)
def submit_reference(  # sync, like the submission of an assessment
    audio: Annotated[UploadFile, File()],
    reference_id: Ref,
    reference_text: Annotated[str, Form(min_length=1, max_length=2000)],
    locale: Annotated[str | None, Form(max_length=32)] = None,
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    chosen = _locale(locale, None)
    if not word_times.split(reference_text):
        raise HTTPException(422, "reference_text has no words")
    data = read_recording(audio)
    try:
        prepare_audio(data)
    except AudioTooLong:
        raise HTTPException(413, f"more than {MAX_SECONDS} s of speech") from None
    except AudioError:
        pass  # silent: accepted, and fails as no_speech
    # One submission per tenant at a time from here to the commit, as for assessments (api/assessments.py).
    db.refresh(tenant, with_for_update=True)
    existing = db.scalar(
        select(Reference).where(Reference.tenant_id == tenant.id, Reference.reference_id == reference_id)
    )
    if existing is not None:
        sent = (reference_text, chosen, hashlib.sha256(data).hexdigest())
        if sent != (existing.reference_text, existing.locale, existing.audio_sha256):
            raise HTTPException(409, "reference_id reused with a different request")
        return _out(existing)
    try:
        ledger.check(db, tenant, None, 1)
    except ledger.QuotaError as exc:
        raise HTTPException(429, exc.code) from None
    if wait := _seconds_to_wait(db, tenant.id):
        raise HTTPException(429, "too_many_references", headers={"Retry-After": str(wait)})
    row_id = uuid.uuid4()
    path, digest = get_storage().save(tenant.id, row_id, data, "wav")
    row = Reference(
        id=row_id,
        tenant_id=tenant.id,
        reference_id=reference_id,
        reference_text=reference_text,
        locale=chosen,
        audio_path=path,
        audio_bytes=len(data),
        audio_sha256=digest,
        audio_ms=duration_ms(data),
    )
    db.add(row)
    db.commit()
    return _out(row)


@router.get("/references/{id}", response_model=ReferenceOut)
def get_reference(
    row_id: Annotated[uuid.UUID, Path(alias="id")],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    row = db.get(Reference, row_id)
    if row is None or row.tenant_id != tenant.id:
        raise HTTPException(404, "reference not found")
    return _out(row)

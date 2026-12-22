import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Assessment, AssessmentStatus, Tenant
from speaking_reviewer.storage import get_storage

router = APIRouter(prefix="/v1", tags=["assessments"])

Ref = Annotated[str, Form(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
ALLOWED_EXT = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/webm": "webm", "audio/ogg": "ogg"}


class AssessmentOut(BaseModel):
    id: uuid.UUID
    attempt_id: str
    status: AssessmentStatus
    result: dict | None = None
    error: str = ""


def _out(a: Assessment) -> AssessmentOut:
    # A job still being retried is just "under review" to the caller; the error text only shows once it gave up.
    return AssessmentOut(
        id=a.id,
        attempt_id=a.attempt_id,
        status=a.status,
        result=a.result,
        error=a.error if a.status == AssessmentStatus.FAILED else "",
    )


@router.post("/assessments", response_model=AssessmentOut, status_code=202)
async def submit(
    audio: Annotated[UploadFile, File()],
    student_ref: Ref,
    attempt_id: Ref,
    reference_text: Annotated[str, Form(min_length=1, max_length=2000)],
    language: Annotated[str, Form(max_length=16, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")] = "en-US",
    criteria: Annotated[str, Form(max_length=4000)] = "{}",
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    existing = db.scalar(
        select(Assessment).where(Assessment.tenant_id == tenant.id, Assessment.attempt_id == attempt_id)
    )
    if existing is not None:  # the LMS retried the same attempt: same job, nothing stored or charged again
        return _out(existing)
    try:
        parsed = json.loads(criteria)
    except ValueError:
        raise HTTPException(422, "criteria must be JSON") from None
    if not isinstance(parsed, dict):
        raise HTTPException(422, "criteria must be a JSON object")
    ext = ALLOWED_EXT.get((audio.content_type or "").lower())
    if ext is None:
        raise HTTPException(415, "unsupported audio type")
    data = await audio.read(get_settings().max_upload_bytes + 1)
    if not data:
        raise HTTPException(422, "empty audio")
    if len(data) > get_settings().max_upload_bytes:
        raise HTTPException(413, "audio too large")
    try:  # preflight: a NEW attempt needs time left. (Already-assessed attempts are never refused later.)
        ledger.check(db, tenant, student_ref, 1)
    except ledger.QuotaError as exc:
        raise HTTPException(429, exc.code) from None
    assessment_id = uuid.uuid4()
    storage = get_storage()
    path, digest = storage.save(tenant.id, assessment_id, data, ext)
    job = Assessment(
        id=assessment_id,
        tenant_id=tenant.id,
        student_ref=student_ref,
        attempt_id=attempt_id,
        reference_text=reference_text,
        language=language,
        criteria=parsed,
        audio_path=path,
        audio_bytes=len(data),
        audio_sha256=digest,
        content_type=audio.content_type or "",
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:  # two submissions of one attempt raced: keep the winner, drop our file
        db.rollback()
        storage.delete(path)
        winner = db.scalar(
            select(Assessment).where(Assessment.tenant_id == tenant.id, Assessment.attempt_id == attempt_id)
        )
        if winner is None:  # pragma: no cover
            raise
        return _out(winner)
    return _out(job)


@router.get("/assessments/{assessment_id}", response_model=AssessmentOut)
def get_assessment(
    assessment_id: Annotated[uuid.UUID, Path()],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    job = db.get(Assessment, assessment_id)
    if job is None or job.tenant_id != tenant.id:
        raise HTTPException(404, "assessment not found")
    return _out(job)

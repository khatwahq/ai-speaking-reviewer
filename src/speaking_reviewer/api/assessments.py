import json
import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Assessment, AssessmentStatus, Tenant
from speaking_reviewer.providers import audio as wav
from speaking_reviewer.storage import get_storage

log = logging.getLogger(__name__)
access_log = logging.getLogger("speaking_reviewer.audio_access")

router = APIRouter(prefix="/v1", tags=["assessments"])

Ref = Annotated[str, Form(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
WAV_TYPES = {"audio/wav", "audio/x-wav", "audio/wave"}  # nothing else until the service can transcode


class Scores(BaseModel):
    accuracy: float
    fluency: float
    completeness: float
    overall: float


class WordError(BaseModel):
    word: str
    type: Literal["mispronunciation", "omission", "insertion"]
    index: int


class AssessmentOut(BaseModel):
    """The fixed result contract. Result fields are null until status is "done"."""

    id: uuid.UUID
    attempt_id: str
    status: Literal["queued", "under_review", "done", "failed"]
    scores: Scores | None = None
    word_errors: list[WordError] | None = None
    evaluation: str | None = None  # short Arabic text
    transcript: str | None = None  # for the LMS only; never sent to DeepSeek
    billed_seconds: float | None = None
    error: str = ""  # only when status is "failed"


def _out(a: Assessment) -> AssessmentOut:
    # Once a run has started, an unfinished job is "under review" to the caller; errors only show once it gave up.
    status = a.status.value
    if a.runs and a.status in (AssessmentStatus.QUEUED, AssessmentStatus.PROCESSING):
        status = "under_review"
    return AssessmentOut(
        id=a.id,
        attempt_id=a.attempt_id,
        status=status,
        error=a.error if a.status == AssessmentStatus.FAILED else "",
        **(a.result or {}),
    )


@router.post("/assessments", response_model=AssessmentOut, status_code=202)
def submit(  # sync: it may wait on the tenant row lock, which must not block the event loop
    audio: Annotated[UploadFile, File()],
    student_ref: Ref,
    attempt_id: Ref,
    reference_text: Annotated[str, Form(min_length=1, max_length=2000)],
    language: Annotated[str, Form(max_length=16, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")] = "en-US",
    criteria: Annotated[str, Form(max_length=4000)] = "{}",
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    same_attempt = select(Assessment).where(Assessment.tenant_id == tenant.id, Assessment.attempt_id == attempt_id)
    existing = db.scalar(same_attempt)
    if existing is not None:  # the LMS retried the same attempt: same job, nothing stored or charged again
        return _out(existing)
    try:
        parsed = json.loads(criteria)
    except ValueError:
        raise HTTPException(422, "criteria must be JSON") from None
    if not isinstance(parsed, dict):
        raise HTTPException(422, "criteria must be a JSON object")
    if (audio.content_type or "").lower() not in WAV_TYPES:
        raise HTTPException(415, "unsupported audio type: send WAV")
    data = audio.file.read(get_settings().max_upload_bytes + 1)
    if not data:
        raise HTTPException(422, "empty audio")
    if len(data) > get_settings().max_upload_bytes:
        raise HTTPException(413, "audio too large")
    try:  # refuse a doomed file now, before it holds any quota
        info = wav.decode_header(data)
    except wav.AudioError as exc:
        raise HTTPException(415, str(exc)) from None
    if (info.sample_rate, info.channels) != (wav.SAMPLE_RATE, wav.CHANNELS):
        raise HTTPException(415, f"audio must be 16 kHz mono PCM16 WAV, got {info.sample_rate} Hz / {info.channels} ch")
    if wav.duration_ms(data) > (wav.MAX_SECONDS + wav.TOLERANCE_SECONDS) * 1000:
        raise HTTPException(422, f"audio longer than {wav.MAX_SECONDS + wav.TOLERANCE_SECONDS} s")
    # One submission per tenant at a time from here to the commit, so each preflight sees the jobs accepted before it.
    db.refresh(tenant, with_for_update=True)
    existing = db.scalar(same_attempt)  # the same attempt may have been accepted while we waited
    if existing is not None:
        return _out(existing)
    try:  # preflight: a NEW attempt needs time left. (Already-assessed attempts are never refused later.)
        ledger.check(db, tenant, student_ref, 1)
    except ledger.QuotaError as exc:
        raise HTTPException(429, exc.code) from None
    assessment_id = uuid.uuid4()
    path, digest = get_storage().save(tenant.id, assessment_id, data, "wav")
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
    db.commit()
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


@router.get("/assessments/{assessment_id}/audio", response_class=FileResponse)
def get_audio(
    assessment_id: Annotated[uuid.UUID, Path()],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    """The student's recording (for the teacher). Tenant-scoped; every access is logged."""
    job = db.get(Assessment, assessment_id)
    if job is None or job.tenant_id != tenant.id:
        raise HTTPException(404, "assessment not found")
    path = get_storage().path(job.audio_path)
    if not path.is_file():
        raise HTTPException(404, "recording not available")
    access_log.info("audio read tenant=%s assessment=%s", tenant.id, job.id)
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})

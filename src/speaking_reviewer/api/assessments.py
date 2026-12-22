import json
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Assessment, AssessmentStatus, Tenant
from speaking_reviewer.providers.audio import (
    CHANNELS,
    MAX_SECONDS,
    SAMPLE_RATE,
    TOLERANCE_SECONDS,
    AudioError,
    decode_header,
    duration_ms,
)
from speaking_reviewer.storage import get_storage

router = APIRouter(prefix="/v1", tags=["assessments"])

Ref = Annotated[str, Form(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
WAV_TYPES = {"audio/wav", "audio/x-wav", "audio/wave"}  # nothing else until the service can transcode


class Scores(BaseModel):
    accuracy: int  # all 0-100
    fluency: int
    completeness: int
    overall: int


class WordErrorOut(BaseModel):
    word: str
    type: Literal["mispronunciation", "omission", "insertion"]
    index: int  # 0-based position among the reference words


class AssessmentOut(BaseModel):
    id: uuid.UUID
    attempt_id: str
    status: Literal["queued", "under_review", "done", "failed"]
    # Null (word_errors empty) until status is "done".
    scores: Scores | None = None
    word_errors: list[WordErrorOut] = []
    evaluation: str | None = None  # short Arabic text
    transcript: str | None = None  # for the tenant only
    billed_seconds: float | None = None
    error: str = ""


def _out(a: Assessment) -> AssessmentOut:
    # Once a run has started, an unfinished job is "under review" to the caller; errors only show once it gave up.
    status = a.status.value
    if a.runs and a.status in (AssessmentStatus.QUEUED, AssessmentStatus.PROCESSING):
        status = "under_review"
    done = dict(a.result or {}) if a.status == AssessmentStatus.DONE else {}
    if "billed_ms" in done:
        done["billed_seconds"] = done.pop("billed_ms") / 1000
    return AssessmentOut(
        **done,
        id=a.id,
        attempt_id=a.attempt_id,
        status=status,
        error=a.error if a.status == AssessmentStatus.FAILED else "",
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
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise HTTPException(415, "unsupported audio type: send WAV")
    # Refuse what the provider would reject anyway, before it holds any quota.
    try:
        info = decode_header(data)
    except AudioError as exc:
        raise HTTPException(415, str(exc)) from None
    if (info.sample_rate, info.channels) != (SAMPLE_RATE, CHANNELS):
        raise HTTPException(415, "unsupported audio: send 16 kHz mono WAV")
    if duration_ms(data) > (MAX_SECONDS + TOLERANCE_SECONDS) * 1000:  # same limit prepare_audio applies before trimming
        raise HTTPException(413, f"recording longer than {MAX_SECONDS + TOLERANCE_SECONDS} s")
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

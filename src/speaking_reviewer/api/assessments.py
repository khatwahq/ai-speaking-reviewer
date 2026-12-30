import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger, rhythm_marks, runtime
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.locales import DEFAULT_LOCALE, PROSODY_LOCALES, canonical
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
from speaking_reviewer.rhythm import words as numbered_words
from speaking_reviewer.storage import get_storage

router = APIRouter(prefix="/v1", tags=["assessments"])

Ref = Annotated[str, Form(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
WAV_TYPES = {"audio/wav", "audio/x-wav", "audio/wave"}  # nothing else until the service can transcode


class Scores(BaseModel):
    accuracy: int  # all 0-100
    fluency: int
    completeness: int
    overall: int  # the provider's own; with prosody on, Azure counts the prosody score in it too
    prosody: int | None = None  # null unless the tenant has prosody on and the locale supports it


class WordErrorOut(BaseModel):
    word: str
    type: Literal["mispronunciation", "omission", "insertion"]
    index: int  # 0-based position among the reference words
    # One short Egyptian-Arabic sentence: what is wrong with the word and how to fix it. Null on results made before
    # this field existed.
    explanation: str | None = None
    note: dict[str, Any] | None = None  # the teacher's note on this word, as it was sent


class RhythmOut(BaseModel):
    index: int  # the word, as in word_errors
    mark: Literal["short_pause", "long_pause", "link", "end"] | None  # what belongs after it
    status: Literal["matched", "missed", "unexpected"] | None  # null: cannot say
    pause_ms: int | None
    azure_break: Literal["unexpected", "missing"] | None  # Azure's own verdict, only with prosody


class AssessmentOut(BaseModel):
    id: uuid.UUID
    attempt_id: str
    status: Literal["queued", "under_review", "done", "failed"]
    locale: str  # BCP-47, as submitted (en-US when it was left out)
    # Null (word_errors empty) until status is "done".
    scores: Scores | None = None
    word_errors: list[WordErrorOut] = []
    evaluation: str | None = None  # short Arabic text
    transcript: str | None = None  # for the tenant only
    billed_seconds: float | None = None
    error: str = ""
    notice: str | None = None  # Arabic, for the student: why this recording waits. Only while the service is paused
    # Additive, null on older results and when nothing can be said about the pauses (rhythm.py).
    rhythm_version: int | None = None
    rhythm_score: int | None = None
    rhythm: list[RhythmOut] | None = None
    rhythm_error: str = ""  # why the teacher's marks could not be used; the recording is marked without them
    fluency_without_rhythm: int | None = None  # the provider's own fluency, when the pauses were counted in


DEFAULT_NOTICE = "التقييم متوقف شوية. تسجيلك محفوظ، وهنقيّمه أول ما نرجع."


def _notice(db: Session, a: Assessment) -> str | None:
    if a.status != AssessmentStatus.QUEUED:
        return None
    s = runtime.read(db).settings
    return (s.service_message or DEFAULT_NOTICE) if s.service_state == "paused" else None


def _out(db: Session, a: Assessment) -> AssessmentOut:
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
        locale=a.language,
        error=a.error if a.status == AssessmentStatus.FAILED else "",
        notice=_notice(db, a),
        rhythm_error=(a.rhythm or {}).get("error", ""),
    )


def _locale(locale: str | None, language: str | None) -> str:
    """The allowlisted locale of a submission: `locale`, else the old `language` field, else the default."""
    given = [v for v in (locale, language) if v not in (None, "")]
    chosen = {canonical(v) or v for v in given}
    if len(chosen) > 1:
        raise HTTPException(422, "unsupported_locale: locale and language disagree")
    if not given:
        return DEFAULT_LOCALE
    code = canonical(given[0])
    if code is None:
        raise HTTPException(422, "unsupported_locale")
    return code


def _same_attempt(db: Session, existing: Assessment, chosen: str | None) -> AssessmentOut:
    """A repeat of an attempt_id is the same job, unless it names a different locale (then it is another request)."""
    if chosen is not None and chosen != existing.language:
        raise HTTPException(409, "attempt_id reused with a different request")
    return _out(db, existing)


def read_recording(audio: UploadFile) -> bytes:
    """The uploaded WAV, or the refusal of what the provider would reject anyway, before it holds any quota."""
    if (audio.content_type or "").lower() not in WAV_TYPES:
        raise HTTPException(415, "unsupported audio type: send WAV")
    data = audio.file.read(get_settings().max_upload_bytes + 1)
    if not data:
        raise HTTPException(422, "empty audio")
    if len(data) > get_settings().max_upload_bytes:
        raise HTTPException(413, "audio too large")
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise HTTPException(415, "unsupported audio type: send WAV")
    try:
        info = decode_header(data)
    except AudioError as exc:
        raise HTTPException(415, str(exc)) from None
    if (info.sample_rate, info.channels) != (SAMPLE_RATE, CHANNELS):
        raise HTTPException(415, "unsupported audio: send 16 kHz mono WAV")
    if duration_ms(data) > (MAX_SECONDS + TOLERANCE_SECONDS) * 1000:  # same limit prepare_audio applies before trimming
        raise HTTPException(413, f"recording longer than {MAX_SECONDS + TOLERANCE_SECONDS} s")
    return data


@router.post(
    "/assessments",
    response_model=AssessmentOut,
    status_code=202,
    responses={409: {"description": "attempt_id was already used with a different locale"}},
)
def submit(  # sync: it may wait on the tenant row lock, which must not block the event loop
    audio: Annotated[UploadFile, File()],
    student_ref: Ref,
    attempt_id: Ref,
    reference_text: Annotated[str, Form(min_length=1, max_length=2000)],
    locale: Annotated[str | None, Form(max_length=32)] = None,
    language: Annotated[str | None, Form(max_length=32, deprecated=True)] = None,  # old name of `locale`
    criteria: Annotated[str, Form(max_length=4000)] = "{}",
    rhythm: Annotated[str | None, Form()] = None,  # the teacher's marks as JSON; never a reason to refuse a recording
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    chosen = _locale(locale, language)
    explicit = chosen if (locale or language) else None  # an omitted locale makes no claim on a retry
    same_attempt = select(Assessment).where(Assessment.tenant_id == tenant.id, Assessment.attempt_id == attempt_id)
    existing = db.scalar(same_attempt)
    if existing is not None:  # the LMS retried the same attempt: same job, nothing stored or charged again
        return _same_attempt(db, existing, explicit)
    if not any(c.isalnum() for c in reference_text):
        raise HTTPException(422, "reference_text has no words")
    try:
        parsed = json.loads(criteria)
    except ValueError:
        raise HTTPException(422, "criteria must be JSON") from None
    if not isinstance(parsed, dict):
        raise HTTPException(422, "criteria must be a JSON object")
    data = read_recording(audio)
    # One submission per tenant at a time from here to the commit, so each preflight sees the jobs accepted before it.
    db.refresh(tenant, with_for_update=True)
    existing = db.scalar(same_attempt)  # the same attempt may have been accepted while we waited
    if existing is not None:
        return _same_attempt(db, existing, explicit)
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
        language=chosen,  # the column keeps its old name; it holds the locale
        prosody=tenant.prosody_enabled and chosen in PROSODY_LOCALES,
        criteria=parsed,
        rhythm=rhythm_marks.accept(reference_text, rhythm),
        audio_path=path,
        audio_bytes=len(data),
        audio_sha256=digest,
        content_type=audio.content_type or "",
    )
    db.add(job)
    db.commit()
    return _out(db, job)


@router.get("/assessments/{assessment_id}", response_model=AssessmentOut)
def get_assessment(
    assessment_id: Annotated[uuid.UUID, Path()],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    job = db.get(Assessment, assessment_id)
    if job is None or job.tenant_id != tenant.id:
        raise HTTPException(404, "assessment not found")
    return _out(db, job)


class RhythmCheckIn(BaseModel):
    reference_text: Annotated[str, Field(min_length=1, max_length=2000)]
    rhythm: Any  # exactly what would be sent with a recording, as an object


class RhythmProblem(BaseModel):
    path: str
    code: Literal[
        "no_such_word",
        "repeated",
        "unknown_mark",
        "only_end_here",
        "empty_note",
        "too_long",
        "syllables_do_not_match",
        "no_such_syllable",
        "wrong_type",
        "too_big",
    ]


class RhythmCheckOut(BaseModel):
    words: list[str]  # numbered from 0, as everywhere
    errors: list[RhythmProblem]  # empty: the marks can be saved


@router.post("/rhythm/check", response_model=RhythmCheckOut, dependencies=[Depends(current_tenant)])
def check_rhythm(body: RhythmCheckIn):
    """For the teacher's editor, before saving. Calls nobody, costs nothing, stores nothing."""
    return RhythmCheckOut(
        words=[word for word, _ in numbered_words(body.reference_text)],
        errors=rhythm_marks.problems(body.reference_text, body.rhythm),
    )

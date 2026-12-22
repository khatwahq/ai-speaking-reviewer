"""The assessment pipeline: trim -> provider -> feedback -> ledger charge. Runs inside a worker, once per claim.

Charging happens only after a successful provider answer, keyed by the LMS attempt id, so provider failures and
retries (of any kind, including a crash after the charge) never bill the customer twice.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.feedback.models import FeedbackInput, FeedbackResult, WordError
from speaking_reviewer.feedback.service import generate_feedback
from speaking_reviewer.jobs import PipelineAuthWait, PipelinePermanent, PipelineTransient
from speaking_reviewer.models import Assessment
from speaking_reviewer.providers.audio import AudioError, prepare_audio
from speaking_reviewer.providers.base import (
    AssessmentResult,
    Provider,
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
)
from speaking_reviewer.providers.registry import get_provider
from speaking_reviewer.storage import AudioStorage, get_storage

log = logging.getLogger(__name__)

_ERROR_TYPES = {"mispronunciation", "omission", "insertion"}


@dataclass
class Pipeline:
    db: Session
    provider: Provider
    storage: AudioStorage
    feedback: Callable[[FeedbackInput], FeedbackResult] = generate_feedback

    def __call__(self, job: Assessment) -> dict:
        try:
            wav = self.storage.read(job.audio_path)
            trimmed, billed_ms = prepare_audio(wav)  # 30 s cap + silence trim; the trimmed length is what is billed
        except (AudioError, OSError) as exc:
            raise PipelinePermanent(f"audio rejected: {exc}") from None
        try:
            assessed = self.provider.assess(trimmed, "wav", job.reference_text, job.language)
        except ProviderAuthError as exc:
            raise PipelineAuthWait(str(exc)) from None
        except ProviderTransientError as exc:
            raise PipelineTransient(str(exc)) from None
        except ProviderPermanentError as exc:
            raise PipelinePermanent(str(exc)) from None
        word_errors = _word_errors(assessed)
        fb = self.feedback(_feedback_input(job, assessed, word_errors))
        ledger.charge(
            self.db,
            job.tenant_id,
            job.student_ref,
            job.attempt_id,
            billed_ms,
            ledger.Measurements(
                provider=assessed.provider,
                deepseek_tokens_cached=fb.tokens_cached,
                deepseek_tokens_uncached=fb.tokens_uncached,
                deepseek_tokens_out=fb.tokens_out,
                cost_micro_usd=assessed.raw_cost_micro_usd + fb.cost_micro_usd,
                storage_bytes=job.audio_bytes,
            ),
        )
        return {
            "scores": _scores(assessed),
            "word_errors": word_errors,
            "evaluation": fb.text,
            "transcript": assessed.transcript,  # goes to the LMS only; the feedback prompt is built separately
            "billed_seconds": round(billed_ms / 1000, 2),
        }


def _scores(r: AssessmentResult) -> dict[str, float]:
    # overall = plain mean of the three V1 criteria; the LMS maps each criterion to the teacher's points.
    return {
        "accuracy": round(r.accuracy, 1),
        "fluency": round(r.fluency, 1),
        "completeness": round(r.completeness, 1),
        "overall": round((r.accuracy + r.fluency + r.completeness) / 3, 1),
    }


def _word_errors(r: AssessmentResult) -> list[dict]:
    return [
        {"word": w.word, "type": w.error_type.lower(), "index": i}
        for i, w in enumerate(r.words)
        if w.error_type.lower() in _ERROR_TYPES
    ]


def _feedback_input(job: Assessment, r: AssessmentResult, word_errors: list[dict]) -> FeedbackInput:
    acc = {i: w.accuracy for i, w in enumerate(r.words)}
    return FeedbackInput(
        accuracy=r.accuracy,
        fluency=r.fluency,
        completeness=r.completeness,
        transcript=r.transcript,
        reference_text=job.reference_text,
        word_errors=[WordError(e["word"], e["type"], acc[e["index"]]) for e in word_errors],
        phoneme_errors=[p.phoneme for w in r.words for p in w.phoneme_errors],
    )


def build_pipeline(db: Session) -> Pipeline:
    return Pipeline(db=db, provider=get_provider(), storage=get_storage())

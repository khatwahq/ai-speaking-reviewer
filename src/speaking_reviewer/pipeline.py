"""One assessment: recording -> provider (which trims the silence, once) -> feedback -> what to store and charge.

A teacher's recording takes the same first step and nothing else: the start and end of each word, no feedback.

No database access here; jobs.run_once commits the returned result and the charge together. The stored result holds the
transcript for the tenant; feedback.deepseek never sends it out.
"""

import logging
from collections.abc import Callable
from datetime import timedelta

from speaking_reviewer import jobs, ledger, rhythm, uncharged
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.feedback import FeedbackInput, WordError, generate_feedback
from speaking_reviewer.feedback.service import FeedbackClient
from speaking_reviewer.feedback.voice import VERSION
from speaking_reviewer.health import NO_PAUSE, Observer, Pause, ignore
from speaking_reviewer.locales import language_name
from speaking_reviewer.models import Assessment, Reference
from speaking_reviewer.providers import (
    AssessmentResult,
    Provider,
    ProviderAuthError,
    ProviderError,
    ProviderNoSpeechError,
    ProviderPermanentError,
    ProviderTransientError,
    ProviderWaitError,
)
from speaking_reviewer.providers.audio import AudioError, cut_from_start_ms
from speaking_reviewer.storage import AudioStorage
from speaking_reviewer.word_times import place, same_text

ERROR_TYPES = {"mispronunciation", "omission", "insertion"}


def word_errors(result: AssessmentResult) -> list[tuple[WordError, int]]:
    """(error, index): the 0-based position among the reference words; an inserted word points at the next one."""
    errors = []
    index = 0
    for word in result.words:
        kind = word.error_type.lower()
        if kind in ERROR_TYPES:
            errors.append((WordError(word.word, kind, word.accuracy), index))
        if kind != "insertion":
            index += 1
    return errors


def _score(value: float) -> int:
    return min(max(round(value), 0), 100)


def scores(result: AssessmentResult) -> dict[str, int | None]:
    overall = result.overall
    if overall is None:
        overall = (result.accuracy + result.fluency + result.completeness) / 3
    return {
        "accuracy": _score(result.accuracy),
        "fluency": _score(result.fluency),
        "completeness": _score(result.completeness),
        "overall": _score(overall),
        "prosody": None if result.prosody is None else _score(result.prosody),
    }


log = logging.getLogger(__name__)


def _count_pauses(result: AssessmentResult, pauses: dict | None, settings: Settings) -> dict:
    """Fluency as this teacher wants it, with the provider's own beside it. Nothing judged: nothing changes."""
    if not pauses or pauses["rhythm_score"] is None:
        return {}
    given, share = scores(result), settings.rhythm_fluency_percent
    mixed = _score((given["fluency"] * (100 - share) + pauses["rhythm_score"] * share) / 100)
    return {"scores": given | {"fluency": mixed}, "fluency_without_rhythm": given["fluency"]}


def _paid_name(provider: str) -> str:
    return "azure_speech" if provider == "azure" else provider


class AssessmentPipeline:
    def __init__(
        self,
        provider: Provider,
        storage: AudioStorage,
        feedback_client: FeedbackClient | None = None,
        observe: Observer = ignore,  # told the outcome of every provider call (the worker records it)
        lost: uncharged.Recorder = uncharged.ignore,  # told what a call cost that no client is charged for
        pause: Pause = NO_PAUSE,  # shared by all workers while the provider answers 429
        settings: Callable[[], Settings] = get_settings,  # asked once per recording (the worker: runtime.current)
        provider_for: Callable[[Settings], Provider] | None = None,  # None: always `provider`
    ):
        self.settings = settings
        self.provider_for = provider_for or (lambda _: provider)
        self.pause = pause
        self.lost = lost
        self.observe = observe
        self.provider = provider
        self.storage = storage
        self.feedback_client = feedback_client  # None: built from the settings (template only without a key)

    def _assess(self, provider: Provider, audio: bytes, text: str, locale: str, prosody: bool) -> AssessmentResult:
        name = _paid_name(provider.name)
        if wait := self.pause.seconds(name):
            raise ProviderWaitError(f"{name} answered 429: waiting", delay_seconds=wait)
        try:
            result = provider.assess(audio, "wav", text, locale, prosody=prosody)
        except ProviderError as exc:
            if exc.code is not None:  # None: the recording was unusable, which says nothing about the provider
                self.observe(name, exc.code)
            if isinstance(exc, ProviderWaitError) and exc.code == "rate_limited":
                self.pause.start(name, exc.delay_seconds)
            elif exc.cost_micro_usd or exc.code not in (None, "timeout", "network"):
                self.pause.end(name)  # it answered, if only with an error (None without a cost: it was never asked)
            if exc.cost_micro_usd:
                self.lost(name, "failed_call", exc.cost_micro_usd)
            raise
        self.observe(name, None)
        return result

    def _hear(self, settings: Settings, audio_path: str, text: str, locale: str, prosody: bool) -> AssessmentResult:
        """The provider's answer, or what the queue has to do without one."""
        try:
            provider = self.provider_for(settings)
        except ProviderPermanentError as exc:  # the panel chose a tier whose key this worker was not started with
            log.critical("OPS_ALERT the chosen provider settings cannot be used, recordings wait: %s", exc)
            raise jobs.PipelineBlocked(str(exc)) from None
        audio = self.storage.read(audio_path)
        try:
            return self._assess(provider, audio, text, locale, prosody)
        except ProviderWaitError as exc:
            raise jobs.PipelineBlocked(str(exc), timedelta(seconds=exc.delay_seconds)) from None
        except ProviderAuthError as exc:  # before its base class, ProviderTransientError
            raise jobs.PipelineBlocked(str(exc)) from None
        except ProviderTransientError as exc:
            raise jobs.PipelineTransient(str(exc)) from None
        except ProviderNoSpeechError as exc:
            raise jobs.PipelineNoSpeech(str(exc)) from None
        except ProviderPermanentError as exc:
            raise jobs.PipelinePermanent(str(exc)) from None

    def reference(self, job: Reference) -> jobs.Outcome:
        """The times of a teacher's words. The error of a failure is the code the client sees (api/references.py)."""
        settings = self.settings()
        try:
            cut = cut_from_start_ms(self.storage.read(job.audio_path))
        except AudioError:  # silent: nobody is asked, nothing is paid
            raise jobs.PipelinePermanent("no_speech") from None
        try:
            result = self._hear(settings, job.audio_path, job.reference_text, job.locale, False)
        except jobs.PipelineNoSpeech:
            raise jobs.PipelinePermanent("no_speech") from None
        words = place(job.reference_text, result.words, cut, job.audio_ms)
        error = None
        if not same_text(result.words):
            error = "does_not_match"
        elif all(w["start_ms"] is None for w in words):
            error = "no word of the text could be given a time"
        if error:
            self.lost(_paid_name(result.provider), "failed_call", result.raw_cost_micro_usd)
            raise jobs.PipelinePermanent(error)
        return jobs.Outcome(
            result={"words": words, "billed_ms": result.audio_ms},
            billed_ms=result.audio_ms,
            measurements=ledger.Measurements(
                provider=result.provider,
                cost_micro_usd=result.raw_cost_micro_usd,
                speech_cost_micro_usd=result.raw_cost_micro_usd,
                feedback_cost_micro_usd=0,
                storage_bytes=job.audio_bytes,
                settings_version=settings.settings_version,
            ),
        )

    def __call__(self, job: Assessment) -> jobs.Outcome:
        settings = self.settings()  # before anything is paid, and the same until this recording is done
        result = self._hear(settings, job.audio_path, job.reference_text, job.language, job.prosody)
        errors = word_errors(result)
        feedback = generate_feedback(
            FeedbackInput(
                accuracy=result.accuracy,
                fluency=result.fluency,
                completeness=result.completeness,
                transcript=result.transcript,
                reference_text=job.reference_text,
                target_language=language_name(job.language),
                word_errors=[e for e, _ in errors],
                max_characters=settings.feedback_max_characters,
                explained_words=settings.feedback_explained_words,
            ),
            self.feedback_client,
            self.observe,
            self.lost,
            settings,
        )
        paid = feedback.provider or feedback.source
        ds = paid == "deepseek"  # the old deepseek_* columns keep meaning "DeepSeek attempts only"
        teacher = job.rhythm if job.rhythm and "error" not in job.rhythm else {}
        pauses = rhythm.assess(
            job.reference_text, result.words, teacher.get("marks"), settings.rhythm_short_ms, settings.rhythm_long_ms
        )
        # A note on the wrong word is worse than none: only when the provider counts the words as the teacher did.
        counted = sum(w.error_type.lower() != "insertion" for w in result.words)
        same_count = counted == len(rhythm.words(job.reference_text))
        notes = {n["index"]: n for n in teacher.get("notes", [])} if same_count else {}
        return jobs.Outcome(
            result={
                "scores": scores(result),
                "word_errors": [
                    {
                        "word": e.word,
                        "type": e.error_type,
                        "index": i,
                        "explanation": feedback.explanations.get(n),
                        "note": None if e.error_type == "insertion" else notes.get(i),
                    }
                    for n, (e, i) in enumerate(errors)
                ],
                "evaluation": feedback.text,
                "voice": {"version": VERSION, "source": feedback.source},  # kept with the result, not in the API
                "transcript": result.transcript,
                **(pauses or {}),
                **(_count_pauses(result, pauses, settings) if teacher.get("count_in_fluency") else {}),
                "billed_ms": result.audio_ms,
            },
            billed_ms=result.audio_ms,
            measurements=ledger.Measurements(
                provider=result.provider,
                deepseek_tokens_cached=feedback.tokens_cached if ds else 0,
                deepseek_tokens_uncached=feedback.tokens_uncached if ds else 0,
                deepseek_tokens_out=feedback.tokens_out if ds else 0,
                feedback_provider=paid,
                feedback_tokens_in=feedback.tokens_uncached,
                feedback_tokens_cached=feedback.tokens_cached,
                feedback_tokens_out=feedback.tokens_out,
                cost_micro_usd=result.raw_cost_micro_usd + feedback.cost_micro_usd,
                speech_cost_micro_usd=result.raw_cost_micro_usd,
                feedback_cost_micro_usd=feedback.cost_micro_usd,
                storage_bytes=job.audio_bytes,
                prosody_used=job.prosody,
                feedback_model=feedback.model,
                settings_version=settings.settings_version,
            ),
        )

"""Provider interface and result types for pronunciation assessment."""

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


class ProviderError(Exception):
    """Base class for provider failures. `code` (health.py) = what went wrong at the provider; None: not its fault.

    `cost_micro_usd` is what the call cost us all the same (0: nothing, or unknown)."""

    cost_micro_usd = 0

    def __init__(self, message: str = "", code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ProviderTransientError(ProviderError):
    """Timeout, 429, 5xx or rejected credentials: the call may be retried."""


class ProviderAuthError(ProviderTransientError):
    """The provider rejected our credentials (401/403): retry after operations fixes the key."""


class ProviderWaitError(ProviderTransientError):
    """The provider cannot take the call now, through no fault of the attempt: wait, without using up a run."""

    def __init__(self, message: str = "", code: str | None = None, delay_seconds: float = 60) -> None:
        super().__init__(message, code)
        self.delay_seconds = delay_seconds


class ProviderPermanentError(ProviderError):
    """Bad audio or missing config: retrying will not help."""


class ProviderNoSpeechError(ProviderPermanentError):
    """The provider listened and recognised no speech."""


@dataclass(frozen=True)
class PhonemeResult:
    phoneme: str
    accuracy: float


@dataclass(frozen=True)
class WordResult:
    word: str
    accuracy: float
    error_type: str  # "None", "Mispronunciation", "Omission", "Insertion", ...
    phonemes: tuple[PhonemeResult, ...] = ()
    start_ms: int | None = None  # in the clip that was sent; None = the provider did not say
    duration_ms: int | None = None
    heard_break: str | None = None  # "unexpected" / "missing": the provider's own pause verdict, with prosody only

    @property
    def phoneme_errors(self) -> tuple[PhonemeResult, ...]:
        """Phonemes scored below 60 (where phoneme detail is available)."""
        return tuple(p for p in self.phonemes if p.accuracy < 60)


@dataclass(frozen=True)
class AssessmentResult:
    accuracy: float  # 0-100
    fluency: float  # 0-100
    completeness: float  # 0-100
    transcript: str
    words: tuple[WordResult, ...]
    audio_ms: int
    provider: str
    raw_cost_micro_usd: int
    overall: float | None = None  # the provider's own overall score, when it has one
    prosody: float | None = None  # only when it was asked for
    extra: dict = field(default_factory=dict)


@runtime_checkable
class Provider(Protocol):
    name: str

    def assess(
        self, audio: bytes, audio_format: str, reference_text: str, language: str, *, prosody: bool = False
    ) -> AssessmentResult:
        """Assess `audio` (e.g. audio_format="wav") against `reference_text` in `language` (e.g. "en-US").

        `prosody` asks for the paid prosody score too."""
        ...

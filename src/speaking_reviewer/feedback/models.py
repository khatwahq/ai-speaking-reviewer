"""Feedback data types. No name or id fields; the transcript stays inside the service (see build_user_message)."""

from dataclasses import dataclass, field
from typing import Literal

ErrorType = Literal["mispronunciation", "omission", "insertion", "none"]


@dataclass(frozen=True)
class WordError:
    word: str
    error_type: ErrorType
    accuracy: float


@dataclass(frozen=True)
class FeedbackInput:
    accuracy: float
    fluency: float
    completeness: float
    transcript: str
    reference_text: str
    word_errors: list[WordError] = field(default_factory=list)
    phoneme_errors: list[str] = field(default_factory=list)
    target_language: str = "English"  # the language being assessed; the feedback itself is always Arabic


@dataclass(frozen=True)
class FeedbackResult:
    text: str
    source: Literal["deepseek", "template"]
    tokens_cached: int = 0
    tokens_uncached: int = 0
    tokens_out: int = 0
    cost_micro_usd: int = 0

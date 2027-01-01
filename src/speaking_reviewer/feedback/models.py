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
    max_characters: int = 480  # of the text the student reads
    explained_words: int = 10  # this many wrong words are sent to the AI and get its note
    target_language: str = "English"  # the language being assessed; the feedback itself is always Arabic


@dataclass(frozen=True)
class FeedbackResult:
    text: str
    source: Literal["anthropic", "deepseek", "openai", "template"]  # whose words these are
    tokens_cached: int = 0  # input tokens served from the provider's prompt cache
    tokens_uncached: int = 0  # input tokens billed at the full rate (the ledger's tokens_in)
    tokens_out: int = 0
    cost_micro_usd: int = 0
    provider: str = ""  # who was paid ("" = whoever `source` names); stays set when the text had to be replaced
    model: str = ""  # the one that answered; "" for the template
    # One short Arabic sentence per wrong word, keyed by its index in FeedbackInput.word_errors (always complete).
    explanations: dict[int, str] = field(default_factory=dict)

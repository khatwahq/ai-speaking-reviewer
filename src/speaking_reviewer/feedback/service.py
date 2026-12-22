import logging
from typing import Protocol

from ..config import get_settings
from .deepseek import DeepSeekFeedbackClient
from .models import FeedbackInput, FeedbackResult
from .templates import render_template

log = logging.getLogger(__name__)
MAX_CHARS = 400


class FeedbackClient(Protocol):
    def generate(self, data: FeedbackInput) -> FeedbackResult: ...


def is_mostly_arabic(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    arabic = sum(1 for c in letters if "\u0600" <= c <= "\u06ff")
    return arabic / len(letters) >= 0.6


def _template(data: FeedbackInput) -> FeedbackResult:
    return FeedbackResult(render_template(data), "template", 0, 0, 0, 0)


def generate_feedback(data: FeedbackInput, client: FeedbackClient | None = None) -> FeedbackResult:
    """Never raises: any failure or unusable model output falls back to the template."""
    try:
        if client is None:
            client = DeepSeekFeedbackClient.from_settings(get_settings())
        if client is None:
            return _template(data)
        result = client.generate(data)
        text = result.text.strip()
        if not text or len(text) > MAX_CHARS or not is_mostly_arabic(text):
            log.warning("feedback: unusable model output, using template")
            return _template(data)
        return result
    except Exception as exc:
        log.warning("feedback: falling back to template (%s)", type(exc).__name__)
        try:
            return _template(data)
        except Exception:
            return FeedbackResult("أحسنت! كمّل تدريب وهتتحسن أكتر.", "template")

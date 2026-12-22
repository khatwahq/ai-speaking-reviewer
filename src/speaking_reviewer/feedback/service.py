import logging
import re
from dataclasses import replace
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
    """English words quoted as «word» are expected in the feedback and do not count against it."""
    letters = [c for c in re.sub(r"«[^«»]{1,30}»", " ", text) if c.isalpha()]
    if not letters:
        return False
    arabic = sum(1 for c in letters if "\u0600" <= c <= "\u06ff")
    return arabic / len(letters) >= 0.6


LAST_RESORT = "أحسنت! كمّل تدريب وهتتحسن أكتر."


def _template_text(data: FeedbackInput) -> str:
    try:
        return render_template(data)
    except Exception:
        return LAST_RESORT


def _template(data: FeedbackInput) -> FeedbackResult:
    return FeedbackResult(_template_text(data), "template")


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
            # The call was paid for: keep its token and cost fields for metering.
            return replace(result, text=_template_text(data), source="template")
        return result
    except Exception as exc:
        log.warning("feedback: falling back to template (%s)", type(exc).__name__)
        return _template(data)

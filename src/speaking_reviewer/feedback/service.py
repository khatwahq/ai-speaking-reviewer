import logging
import re
from dataclasses import replace
from typing import Protocol

from ..config import Settings, get_settings
from .anthropic_client import AnthropicFeedbackClient
from .deepseek import DeepSeekFeedbackClient, FeedbackError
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


class FeedbackChain:
    """Tries each provider in order. An error or timeout falls through to the next one; the first answer wins.

    Only a call that returned is ever charged, and only that one: a provider that failed produced no usage, so the
    tenant is never billed for two providers on one attempt. Raises FeedbackError when every provider failed.
    """

    def __init__(self, clients: list[FeedbackClient]) -> None:
        self.clients = clients

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        for client in self.clients:
            try:
                return client.generate(data)
            except Exception as exc:
                # FeedbackError text is written by our clients and never holds a key; others show their class only.
                why = str(exc) if isinstance(exc, FeedbackError) else type(exc).__name__
                log.warning("feedback: %s failed (%s), trying the next provider", type(client).__name__, why)
        raise FeedbackError("every feedback provider failed")


def build_chain(settings: Settings) -> FeedbackClient | None:
    """The configured providers that have a key, in order. None = nothing to call, use the template."""
    builders = {"anthropic": AnthropicFeedbackClient.from_settings, "deepseek": DeepSeekFeedbackClient.from_settings}
    clients = []
    for name in settings.feedback_chain():
        if name == "template":
            break  # the template is the end of every chain
        client = builders[name](settings)
        if client is not None:
            clients.append(client)
    return FeedbackChain(clients) if clients else None


LAST_RESORT = "أحسنت! كمّل تدريب وهتتحسن أكتر."


def _template_text(data: FeedbackInput) -> str:
    try:
        return render_template(data)
    except Exception:
        return LAST_RESORT


def _template(data: FeedbackInput) -> FeedbackResult:
    return FeedbackResult(_template_text(data), "template", provider="template")


def generate_feedback(data: FeedbackInput, client: FeedbackClient | None = None) -> FeedbackResult:
    """Never raises: any failure or unusable model output falls back to the template."""
    try:
        if client is None:
            client = build_chain(get_settings())
        if client is None:
            return _template(data)
        result = client.generate(data)
        text = result.text.strip()
        if not text or len(text) > MAX_CHARS or not is_mostly_arabic(text):
            log.warning("feedback: unusable model output, using template")
            # The call was paid for: keep its token and cost fields for metering.
            return replace(
                result, text=_template_text(data), source="template", provider=result.provider or result.source
            )
        return result
    except Exception as exc:
        log.warning("feedback: falling back to template (%s)", type(exc).__name__)
        return _template(data)

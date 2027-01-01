import logging
from dataclasses import replace
from typing import Protocol

from .. import uncharged
from ..config import Settings, get_settings
from ..health import Observer, ignore
from .anthropic_client import AnthropicFeedbackClient
from .deepseek import DeepSeekFeedbackClient, FeedbackError
from .models import FeedbackInput, FeedbackResult
from .openai_client import OpenAIFeedbackClient
from .templates import template_reply
from .voice import UNHEARD, UNHEARD_TEXT, compose, enforce, level, parse

log = logging.getLogger(__name__)
TRIES = 2  # an unusable answer is asked for once more, then the next provider
LONGEST_SECONDS = 48  # every try of every provider together: keeps a recording under the worker's 120 s (config.py)


class FeedbackClient(Protocol):
    def generate(self, data: FeedbackInput) -> FeedbackResult: ...


def in_our_voice(data: FeedbackInput, result: FeedbackResult) -> FeedbackResult:
    """One provider's JSON as the student will read it. Raises FeedbackError, with what the call cost, when unusable."""
    try:
        reply = enforce(parse(result.text), data, template_reply(data))
    except ValueError as exc:
        raise FeedbackError(f"unusable answer: {exc}", "bad_reply", result.cost_micro_usd) from None
    return replace(result, text=compose(reply, data), explanations=reply.words)


class FeedbackChain:
    """Tries each provider in order; the first usable answer wins and is the only one the tenant is charged for.

    An error or timeout goes on to the next provider; an unusable answer is asked for once more first. A call that cost
    us money all the same is told to `lost`. Raises FeedbackError when every provider failed.
    """

    def __init__(
        self, clients: list[FeedbackClient], observe: Observer = ignore, lost: uncharged.Recorder = uncharged.ignore
    ) -> None:
        self.clients = clients
        self.lost = lost
        self.observe = observe  # told the outcome of every call

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        for client in self.clients:
            for _ in range(TRIES):
                answered = False
                try:
                    raw = client.generate(data)
                    answered = True
                    result = in_our_voice(data, raw)
                except Exception as exc:
                    self.observe(getattr(client, "name", ""), getattr(exc, "code", None) or "error")
                    if cost := getattr(exc, "cost_micro_usd", 0):
                        self.lost(getattr(client, "name", ""), "failed_call", cost)
                    # FeedbackError text is written by us and never holds a key; others show their class only.
                    why = str(exc) if isinstance(exc, FeedbackError) else type(exc).__name__
                    log.warning("feedback: %s failed (%s)", type(client).__name__, why)
                    if not answered:
                        break
                    continue
                self.observe(getattr(client, "name", ""), None)
                return replace(result, model=getattr(client, "model", ""))
        raise FeedbackError("every feedback provider failed")


BUILDERS = {
    "anthropic": AnthropicFeedbackClient.from_settings,
    "deepseek": DeepSeekFeedbackClient.from_settings,
    "openai": OpenAIFeedbackClient.from_settings,
}


def _clients(settings: Settings) -> list[FeedbackClient]:
    clients = []
    for name in settings.feedback_chain():
        if name == "template":
            break  # the template is the end of every chain
        client = BUILDERS[name](settings)
        if client is not None:
            clients.append(client)
    return clients


def build_chain(
    settings: Settings, observe: Observer = ignore, lost: uncharged.Recorder = uncharged.ignore
) -> FeedbackChain | None:
    """The configured providers that have a key, in order. None = nothing to call, use the template."""
    clients = _clients(settings)
    if clients and settings.feedback_timeout_seconds > (share := LONGEST_SECONDS / (TRIES * len(clients))):
        clients = _clients(settings.model_copy(update={"feedback_timeout_seconds": share}))
    return FeedbackChain(clients, observe, lost) if clients else None


LAST_RESORT = "أحسنت! كمّل تدريب وهتتحسن أكتر."


def _template(data: FeedbackInput) -> FeedbackResult:
    try:
        reply = template_reply(data) if level(data) != UNHEARD else None
        text, notes = (compose(reply, data), reply.words) if reply else (UNHEARD_TEXT, {})
    except Exception:
        text, notes = LAST_RESORT, {}
    return FeedbackResult(text, "template", provider="template", explanations=notes)


def generate_feedback(
    data: FeedbackInput,
    client: FeedbackClient | None = None,
    observe: Observer = ignore,
    lost: uncharged.Recorder = uncharged.ignore,
    settings: Settings | None = None,
) -> FeedbackResult:
    """Never raises: when no provider gives a usable answer, the template does."""
    try:
        if level(data) == UNHEARD:
            return _template(data)  # nothing to judge, so nothing to pay for
        chain = client or build_chain(settings or get_settings(), observe, lost)
        if chain is None:
            return _template(data)
        if not isinstance(chain, FeedbackChain):
            chain = FeedbackChain([chain], observe, lost)
        return chain.generate(data)
    except Exception as exc:
        log.warning("feedback: falling back to template (%s)", type(exc).__name__)
        return _template(data)

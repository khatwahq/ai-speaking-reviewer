import json
import logging
import re
from dataclasses import replace
from typing import Protocol

from .. import uncharged
from ..config import Settings, get_settings
from ..health import Observer, ignore
from .anthropic_client import AnthropicFeedbackClient
from .deepseek import DeepSeekFeedbackClient, FeedbackError
from .models import FeedbackInput, FeedbackResult
from .prompt import sent_errors
from .templates import generic_explanation, render_template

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

    Only a call that returned is ever charged, and only that one: the tenant is never billed for two providers on one
    attempt. A failed call that cost us money all the same is told to `lost`. Raises
    FeedbackError when every provider failed.
    """

    def __init__(
        self, clients: list[FeedbackClient], observe: Observer = ignore, lost: uncharged.Recorder = uncharged.ignore
    ) -> None:
        self.clients = clients
        self.lost = lost
        self.observe = observe  # told the outcome of every call

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        for client in self.clients:
            try:
                result = client.generate(data)
            except Exception as exc:
                self.observe(getattr(client, "name", ""), getattr(exc, "code", None) or "error")
                if cost := getattr(exc, "cost_micro_usd", 0):
                    self.lost(getattr(client, "name", ""), "failed_call", cost)
                # FeedbackError text is written by our clients and never holds a key; others show their class only.
                why = str(exc) if isinstance(exc, FeedbackError) else type(exc).__name__
                log.warning("feedback: %s failed (%s), trying the next provider", type(client).__name__, why)
                continue
            self.observe(getattr(client, "name", ""), None)
            return result
        raise FeedbackError("every feedback provider failed")


def build_chain(
    settings: Settings, observe: Observer = ignore, lost: uncharged.Recorder = uncharged.ignore
) -> FeedbackClient | None:
    """The configured providers that have a key, in order. None = nothing to call, use the template."""
    builders = {"anthropic": AnthropicFeedbackClient.from_settings, "deepseek": DeepSeekFeedbackClient.from_settings}
    clients = []
    for name in settings.feedback_chain():
        if name == "template":
            break  # the template is the end of every chain
        client = builders[name](settings)
        if client is not None:
            clients.append(client)
    return FeedbackChain(clients, observe, lost) if clients else None


MAX_EXPLANATION_CHARS = 100  # the prompt asks for 80; a longer one is not a one-liner and is replaced


def parse_reply(raw: str, valid_ids: set[int] | None = None) -> tuple[str, dict[int, str]]:
    """(evaluation, {error id: explanation}) from the model's JSON. A plain-text reply is just the evaluation.

    Only ids that were actually sent (`valid_ids`) are accepted; anything else the model invented is dropped."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    if not text.startswith("{"):
        return raw.strip(), {}
    try:
        body = json.loads(text)
        evaluation = body.get("evaluation")
        if not isinstance(evaluation, str):
            return "", {}
        found = body.get("explanations")
        out: dict[int, str] = {}
        for key, value in (found if isinstance(found, dict) else {}).items():
            if isinstance(value, str) and str(key).isdigit() and (valid_ids is None or int(key) in valid_ids):
                value = value.strip()
                if value and len(value) <= MAX_EXPLANATION_CHARS and is_mostly_arabic(value):
                    out[int(key)] = value
        return evaluation.strip(), out
    except (ValueError, AttributeError):
        return "", {}


def _complete(data: FeedbackInput, got: dict[int, str]) -> dict[int, str]:
    """An explanation for every error: the model's where it gave a usable one, else the generic sentence."""
    return {
        i: got.get(i) or generic_explanation(e.error_type)
        for i, e in enumerate(data.word_errors)
        if e.error_type != "none"
    }


LAST_RESORT = "أحسنت! كمّل تدريب وهتتحسن أكتر."


def _template_text(data: FeedbackInput) -> str:
    try:
        return render_template(data)
    except Exception:
        return LAST_RESORT


def _template(data: FeedbackInput) -> FeedbackResult:
    return FeedbackResult(_template_text(data), "template", provider="template", explanations=_complete(data, {}))


def finalize(data: FeedbackInput, result: FeedbackResult) -> FeedbackResult:
    """What the service stores for one provider reply: the evaluation text and an explanation for every error.

    The reply is JSON (evaluation + explanations); a reply that is not usable becomes the template text, keeping the
    paid usage. Used by generate_feedback and by scripts/feedback_eval.py, so the comparison shows what is stored."""
    text, explained = parse_reply(result.text, {i for i, _ in sent_errors(data)})
    text = text.strip()
    result = replace(result, text=text, explanations=_complete(data, explained))
    if not text or len(text) > MAX_CHARS or not is_mostly_arabic(text):
        log.warning("feedback: unusable model output, using template")
        # The call was paid for: keep its token and cost fields for metering.
        return replace(result, text=_template_text(data), source="template", provider=result.provider or result.source)
    return result


def generate_feedback(
    data: FeedbackInput,
    client: FeedbackClient | None = None,
    observe: Observer = ignore,
    lost: uncharged.Recorder = uncharged.ignore,
) -> FeedbackResult:
    """Never raises: any failure or unusable model output falls back to the template."""
    try:
        if client is None:
            client = build_chain(get_settings(), observe, lost)
        if client is None:
            return _template(data)
        return finalize(data, client.generate(data))
    except Exception as exc:
        log.warning("feedback: falling back to template (%s)", type(exc).__name__)
        return _template(data)

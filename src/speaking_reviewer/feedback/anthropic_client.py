"""Claude (Haiku 5.5) client for short Arabic student feedback, through the official Anthropic SDK."""

import logging
import math

import anthropic

from ..health import http_code
from .deepseek import FeedbackError
from .models import FeedbackInput, FeedbackResult
from .prompt import SYSTEM_PROMPT, build_user_message

# Arabic costs more tokens than English; evaluation (60 words) + up to 10 one-line explanations. Thinking is off.
MAX_TOKENS = 900
_PER_MILLION = 1_000_000
# A refusal before any output is billed in these categories only; one after some output always is.
# Source: platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/pricing (25 Dec).
BILLED_REFUSALS = ("bio", "frontier_llm", "reasoning_extraction")
log = logging.getLogger(__name__)


class AnthropicFeedbackClient:
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str = "claude-haiku-5-5",
        price_input: int = 100_000,
        price_output: int = 500_000,
        price_cache_read: int = 10_000,
        price_cache_write: int = 125_000,
        timeout: float = 8.0,
        sdk=None,
    ) -> None:
        self._model = model
        self._prices = (price_input, price_output, price_cache_read, price_cache_write)
        # No SDK retries: the chain falls through to the next provider instead, and the wait stays bounded.
        self._sdk = sdk or anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=0)

    def __repr__(self) -> str:
        return f"AnthropicFeedbackClient(model={self._model!r})"

    @classmethod
    def from_settings(cls, settings) -> "AnthropicFeedbackClient | None":
        if not settings.anthropic_api_key:
            return None
        return cls(
            settings.anthropic_api_key,
            settings.anthropic_model,
            settings.anthropic_price_input_micro_usd,
            settings.anthropic_price_output_micro_usd,
            settings.anthropic_price_cache_read_micro_usd,
            settings.anthropic_price_cache_write_micro_usd,
        )

    def ping(self) -> int:
        """The smallest real call (one output token) with the same key, model and parameters. Returns its cost."""
        return self._usage(self._create("ping", 1))[3]

    def _usage(self, resp) -> tuple[int, int, int, int]:
        """(cache read, other input, output) tokens and what they cost."""
        try:
            u = resp.usage
            read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
            write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
            fresh = int(u.input_tokens or 0)
            out = int(u.output_tokens or 0)
        except Exception as exc:
            raise FeedbackError(f"Anthropic request failed: {type(exc).__name__}", "bad_reply") from None
        p_in, p_out, p_read, p_write = self._prices
        cost = math.ceil((fresh * p_in + write * p_write + read * p_read + out * p_out) / _PER_MILLION)
        return read, fresh + write, out, cost

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        resp = self._create(build_user_message(data), MAX_TOKENS)
        read, tokens_in, out, cost = self._usage(resp)
        if resp.stop_reason == "refusal":
            category = getattr(getattr(resp, "stop_details", None), "category", None)
            raise FeedbackError("refused", "refused", cost if resp.content or category in BILLED_REFUSALS else 0)
        try:
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        except Exception as exc:
            raise FeedbackError(f"Anthropic request failed: {type(exc).__name__}", "bad_reply", cost) from None
        if resp.stop_reason == "max_tokens":
            # Cut off: the JSON is probably unfinished and the service will use the template text.
            log.warning("anthropic feedback reply cut at max_tokens (%s output tokens)", out)
        return FeedbackResult(text, "anthropic", read, tokens_in, out, cost, "anthropic")

    def _create(self, user_message: str, max_tokens: int):
        try:
            resp = self._sdk.messages.create(
                model=self._model,
                max_tokens=max_tokens,
                # The constant prompt first and marked cacheable (it only caches once it is long enough for the model).
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user_message}],
                thinking={"type": "disabled"},  # a short reply: no hidden reasoning to wait for or pay for
                output_config={"effort": "low"},
            )
            _ = resp.stop_reason, resp.usage  # a reply that is not a message at all fails here
            return resp
        except anthropic.APIStatusError as exc:
            if exc.status_code in (400, 401, 402, 403, 404, 422):
                # The request itself was refused (a bad parameter, a bad key, a wrong model name, no credit): it will
                # fail on EVERY attempt, so say so loudly instead of silently falling back forever.
                log.critical(
                    "OPS_ALERT anthropic feedback request rejected: HTTP %s %s (model %s): %s",
                    exc.status_code,
                    type(exc).__name__,
                    self._model,
                    str(getattr(exc, "message", ""))[:300],  # Anthropic's own error text; it never echoes the key
                )
            raise FeedbackError(
                f"Anthropic HTTP {exc.status_code} {type(exc).__name__}", http_code(exc.status_code)
            ) from None
        except Exception as exc:  # timeouts, network errors and anything odd; never carry the key
            code = "bad_reply"
            if isinstance(exc, anthropic.APIConnectionError):
                code = "timeout" if isinstance(exc, anthropic.APITimeoutError) else "network"
            raise FeedbackError(f"Anthropic request failed: {type(exc).__name__}", code) from None

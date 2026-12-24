"""Claude (Haiku 5.5) client for short Arabic student feedback, through the official Anthropic SDK."""

import logging
import math

import anthropic

from .deepseek import FeedbackError
from .models import FeedbackInput, FeedbackResult
from .prompt import SYSTEM_PROMPT, build_user_message

# Arabic costs more tokens than English; evaluation (60 words) + up to 10 one-line explanations. Thinking is off.
MAX_TOKENS = 900
_PER_MILLION = 1_000_000
log = logging.getLogger(__name__)


class AnthropicFeedbackClient:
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

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        try:
            resp = self._sdk.messages.create(
                model=self._model,
                max_tokens=MAX_TOKENS,
                # The constant prompt first and marked cacheable (it only caches once it is long enough for the model).
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": build_user_message(data)}],
                thinking={"type": "disabled"},  # a short reply: no hidden reasoning to wait for or pay for
                output_config={"effort": "low"},
            )
            if resp.stop_reason == "refusal":
                raise FeedbackError("refused")
            if resp.stop_reason == "max_tokens":
                # Cut off: the JSON is probably unfinished and the service will use the template text.
                log.warning("anthropic feedback reply cut at max_tokens (%s output tokens)", resp.usage.output_tokens)
            u = resp.usage
            read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
            write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
            fresh = int(u.input_tokens or 0)
            out = int(u.output_tokens or 0)
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        except FeedbackError:
            raise
        except anthropic.APIStatusError as exc:
            if exc.status_code in (400, 401, 403, 404, 422):
                # The request itself was refused (a bad parameter, a bad key, a wrong model name): it will fail on
                # EVERY attempt, so say so loudly instead of silently falling back forever.
                log.critical(
                    "OPS_ALERT anthropic feedback request rejected: HTTP %s %s (model %s): %s",
                    exc.status_code,
                    type(exc).__name__,
                    self._model,
                    str(getattr(exc, "message", ""))[:300],  # Anthropic's own error text; it never echoes the key
                )
            raise FeedbackError(f"Anthropic HTTP {exc.status_code} {type(exc).__name__}") from None
        except Exception as exc:  # timeouts, network errors and anything odd; never carry the key
            raise FeedbackError(f"Anthropic request failed: {type(exc).__name__}") from None
        p_in, p_out, p_read, p_write = self._prices
        cost = math.ceil((fresh * p_in + write * p_write + read * p_read + out * p_out) / _PER_MILLION)
        return FeedbackResult(text, "anthropic", read, fresh + write, out, cost, "anthropic")

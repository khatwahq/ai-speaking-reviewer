"""OpenAI chat-completions client, with the same prompt, schema and voice as the others.

gpt-5-nano was shut down on 11 Dec 2026; its named replacement is gpt-6-luna
(developers.openai.com/api/docs/deprecations).
"""

import math

from .deepseek import _PER_MILLION, DeepSeekFeedbackClient, FeedbackError
from .models import FeedbackResult
from .prompt import SCHEMA


class OpenAIFeedbackClient(DeepSeekFeedbackClient):
    """The same HTTP call as DeepSeek's; the parameters, the usage fields and the refusals differ."""

    name = "openai"
    label = "OpenAI"
    ping_tokens = 16  # OpenAI may answer 400 to a smaller cap, and a good key would look bad

    @classmethod
    def from_settings(cls, settings) -> "OpenAIFeedbackClient | None":
        if not settings.openai_api_key:
            return None
        client = cls(
            settings.openai_api_key,
            settings.openai_base_url,
            settings.openai_model,
            timeout=settings.feedback_timeout_seconds,
        )
        client._prices = (
            settings.openai_price_cache_read_micro_usd,
            settings.openai_price_input_micro_usd,
            settings.openai_price_output_micro_usd,
            settings.openai_price_cache_write_micro_usd,
        )
        return client

    def _payload(self, messages: list[dict], max_tokens: int) -> dict:
        return {
            "model": self.model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
            "reasoning_effort": "none",  # a short reply: no hidden reasoning to wait for or pay for
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "feedback", "strict": True, "schema": SCHEMA},
            },
            "store": False,  # never keep a student's exercise in the provider's logs
        }

    def _usage(self, body: dict) -> tuple[int, int, int, int]:
        """Cached and written tokens are taken as part of prompt_tokens; OpenAI's reference does not say so in words."""
        try:
            usage = body.get("usage") or {}
            details = usage.get("prompt_tokens_details") or {}
            cached = max(int(details.get("cached_tokens") or 0), 0)
            written = max(int(details.get("cache_write_tokens") or 0), 0)
            fresh = max(int(usage.get("prompt_tokens") or 0) - cached - written, 0)
            out = max(int(usage.get("completion_tokens") or 0), 0)
        except (AttributeError, TypeError, ValueError) as exc:
            raise FeedbackError(f"OpenAI request failed: {type(exc).__name__}", "bad_reply") from None
        p_read, p_in, p_out, p_write = self._prices
        cost = math.ceil((cached * p_read + fresh * p_in + written * p_write + out * p_out) / _PER_MILLION)
        return cached, fresh + written, out, cost

    def _result(self, body: dict, text: str) -> FeedbackResult:
        result = super()._result(body, text)
        choice = (body.get("choices") or [{}])[0]
        if choice.get("finish_reason") == "content_filter" or (choice.get("message") or {}).get("refusal"):
            raise FeedbackError("refused", "refused", result.cost_micro_usd)
        return result

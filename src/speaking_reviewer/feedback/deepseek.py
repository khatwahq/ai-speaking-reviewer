"""DeepSeek chat-completions client for short Arabic student feedback."""

__all__ = ["MAX_TOKENS", "SYSTEM_PROMPT", "DeepSeekFeedbackClient", "FeedbackError", "build_user_message"]

import math

import httpx

from ..health import http_code
from .models import FeedbackInput, FeedbackResult
from .prompt import MAX_TOKENS, SYSTEM_PROMPT, build_user_message


class FeedbackError(Exception):
    """Any failure talking to a feedback provider. Messages never contain an API key; `code` is one of health.py's.

    `cost_micro_usd` is what the call cost us all the same (0: nothing, or unknown)."""

    def __init__(self, message: str = "", code: str = "error", cost_micro_usd: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.cost_micro_usd = cost_micro_usd


_PER_MILLION = 1_000_000


def compute_cost_micro_usd(
    cached: int, uncached: int, out: int, hit_price: int, miss_price: int, out_price: int
) -> int:
    """Prices are micro-USD per 1M tokens. Rounded up so non-zero usage never costs 0."""
    return math.ceil((cached * hit_price + uncached * miss_price + out * out_price) / _PER_MILLION)


class DeepSeekFeedbackClient:
    name = "deepseek"
    label = "DeepSeek"
    ping_tokens = 1

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-flash",
        price_cache_hit: int = 6_000,
        price_cache_miss: int = 300_000,
        price_output: int = 1_200_000,
        timeout: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self._prices = (price_cache_hit, price_cache_miss, price_output)
        self._timeout = timeout
        self._transport = transport

    def __repr__(self) -> str:
        return f"{type(self).__name__}(model={self.model!r})"

    @classmethod
    def from_settings(cls, settings) -> "DeepSeekFeedbackClient | None":
        if not settings.deepseek_api_key:
            return None
        return cls(
            settings.deepseek_api_key,
            settings.deepseek_base_url,
            settings.deepseek_model,
            settings.deepseek_price_cache_hit_micro_usd,
            settings.deepseek_price_cache_miss_micro_usd,
            settings.deepseek_price_output_micro_usd,
            timeout=settings.feedback_timeout_seconds,
        )

    def ping(self) -> int:
        """The smallest real call with the same key, model and parameters. Returns its cost."""
        return self._usage(self._post("ping", self.ping_tokens))[3]

    def _usage(self, body: dict) -> tuple[int, int, int, int]:
        """(cached input, other input, output) tokens and what they cost."""
        try:
            usage = body.get("usage") or {}
            tokens = (
                max(int(usage.get("prompt_cache_hit_tokens") or 0), 0),
                max(int(usage.get("prompt_cache_miss_tokens") or 0), 0),
                max(int(usage.get("completion_tokens") or 0), 0),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise FeedbackError(f"DeepSeek request failed: {type(exc).__name__}", "bad_reply") from None
        return *tokens, compute_cost_micro_usd(*tokens, *self._prices)

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        body = self._post(build_user_message(data), MAX_TOKENS)
        try:
            text = str(body["choices"][0]["message"]["content"] or "").strip()
        except (AttributeError, KeyError, IndexError, TypeError):
            text = ""  # still billed: the service refuses it and counts the cost
        return self._result(body, text)

    def _result(self, body: dict, text: str) -> FeedbackResult:
        cached, uncached, out, cost = self._usage(body)
        return FeedbackResult(text, self.name, cached, uncached, out, cost, self.name)

    def _payload(self, messages: list[dict], max_tokens: int) -> dict:
        return {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.7,
            # Thinking is on by default: slower, billed as output, and it ignores temperature.
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},  # it has no strict schema: voice.parse checks every reply
            "stream": False,
        }

    def _post(self, user_message: str, max_tokens: int) -> dict:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_message}]
        payload = self._payload(messages, max_tokens)
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as http:
                resp = http.post(self._url, json=payload, headers={"Authorization": f"Bearer {self._api_key}"})
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FeedbackError(f"{self.label} HTTP {status}", http_code(status)) from None
        except Exception as exc:
            code = "timeout" if isinstance(exc, httpx.TimeoutException) else "bad_reply"
            if isinstance(exc, httpx.TransportError) and code != "timeout":
                code = "network"
            raise FeedbackError(f"{self.label} request failed: {type(exc).__name__}", code) from None

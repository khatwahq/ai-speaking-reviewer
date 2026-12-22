"""DeepSeek chat-completions client for short Arabic student feedback."""

import json
import math
from dataclasses import asdict

import httpx

from .models import FeedbackInput, FeedbackResult

# Constant and always first in the request so DeepSeek context caching hits.
SYSTEM_PROMPT = (
    "أنت مدرّس لغة عربية ودود تقيّم قراءة طالب بصوت عالي. "
    "ستصلك نتائج التقييم الآلي كبيانات JSON: الدرجات من 100، والنص المرجعي، وما قاله الطالب، والكلمات التي أخطأ فيها. "
    "اكتب تقييمًا قصيرًا بالعربية البسيطة الودودة (لهجة مصرية مبسّطة أو فصحى خفيفة)، بحد أقصى 60 كلمة. "
    "كن مشجعًا وحدّد من كلمة إلى ثلاث كلمات أخطأ فيها الطالب مع نصيحة عملية قصيرة. "
    "لا تذكر الدرجات كجدول أو قائمة أرقام، ولا تستخدم رموزًا تعبيرية، ولا تطلب أي بيانات شخصية. "
    "اكتب نص التقييم فقط دون عناوين."
)
MAX_TOKENS = 250
_PER_MILLION = 1_000_000


class FeedbackError(Exception):
    """Any failure talking to DeepSeek. Messages never contain the API key."""


def build_user_message(data: FeedbackInput) -> str:
    """Serialize only the FeedbackInput fields (no personal data exists in the type)."""
    return json.dumps(asdict(data), ensure_ascii=False, sort_keys=True)


def compute_cost_micro_usd(
    cached: int, uncached: int, out: int, hit_price: int, miss_price: int, out_price: int
) -> int:
    """Prices are micro-USD per 1M tokens. Rounded up so non-zero usage never costs 0."""
    return math.ceil((cached * hit_price + uncached * miss_price + out * out_price) / _PER_MILLION)


class DeepSeekFeedbackClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        price_cache_hit: int = 70_000,
        price_cache_miss: int = 270_000,
        price_output: int = 1_100_000,
        timeout: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._prices = (price_cache_hit, price_cache_miss, price_output)
        self._timeout = timeout
        self._transport = transport

    def __repr__(self) -> str:
        return f"DeepSeekFeedbackClient(model={self._model!r})"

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
        )

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_message(data)},
            ],
            "max_tokens": MAX_TOKENS,
            "temperature": 0.7,
            "stream": False,
        }
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as http:
                resp = http.post(self._url, json=payload, headers={"Authorization": f"Bearer {self._api_key}"})
            resp.raise_for_status()
            body = resp.json()
            text = str(body["choices"][0]["message"]["content"]).strip()
            usage = body.get("usage") or {}
            cached = int(usage.get("prompt_cache_hit_tokens") or 0)
            uncached = int(usage.get("prompt_cache_miss_tokens") or 0)
            out = int(usage.get("completion_tokens") or 0)
        except Exception as exc:
            raise FeedbackError(f"DeepSeek request failed: {type(exc).__name__}") from None
        cost = compute_cost_micro_usd(cached, uncached, out, *self._prices)
        return FeedbackResult(text, "deepseek", cached, uncached, out, cost)

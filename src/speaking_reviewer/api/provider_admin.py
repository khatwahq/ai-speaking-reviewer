"""Provider status and connection test for the Control Plane. Never returns a key: at most its last 4 characters."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import health, uncharged
from speaking_reviewer.api.deps import require_admin
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import DeepSeekFeedbackClient, FeedbackError
from speaking_reviewer.locales import PROSODY_LOCALES
from speaking_reviewer.models import ProviderHealth
from speaking_reviewer.providers.azure import (
    MICRO_USD_PER_HOUR,
    PROSODY_EXTRA_MICRO_USD_PER_HOUR,
    AzurePronunciationProvider,
)
from speaking_reviewer.providers.base import ProviderError

router = APIRouter(prefix="/admin/providers", dependencies=[Depends(require_admin)], tags=["admin"])

ProviderId = Literal["azure_speech", "anthropic", "deepseek"]
MIN_KEY_FOR_LAST4 = 16


class ProviderOut(BaseModel):
    id: ProviderId
    configured: bool
    key_last4: str | None
    role: Literal["primary", "fallback", "off"]  # off: not used by the current settings, whatever its key
    region: str | None = None
    model: str | None = None
    prosody: bool | None = None  # always null: a choice per tenant (prosody_enabled), not of the provider
    price_micro_usd_per_hour: int | None = None  # our estimate per audio hour; azure_speech only
    prosody_extra_micro_usd_per_hour: int | None = None
    prosody_locales: list[str] | None = None
    last_ok_at: datetime | None = None
    last_error_at: datetime | None = None
    last_error_code: str | None = None


class ProvidersOut(BaseModel):
    providers: list[ProviderOut]


class ProviderTestOut(BaseModel):
    ok: bool
    code: str | None
    checked_at: datetime


def _last4(key: str) -> str | None:
    return key[-4:] if len(key) >= MIN_KEY_FOR_LAST4 else None


def _describe(s: Settings) -> list[dict]:
    chain = s.feedback_chain()
    if "template" in chain:
        chain = chain[: chain.index("template")]  # nothing after the template is ever called

    def role(name: str) -> str:
        return "off" if name not in chain else "primary" if chain[0] == name else "fallback"

    return [
        {
            "id": "azure_speech",
            "configured": bool(s.azure_speech_key and s.azure_speech_region),
            "key_last4": _last4(s.azure_speech_key),
            "role": "primary" if s.provider.lower() == "azure" else "off",
            "region": s.azure_speech_region or None,
            "price_micro_usd_per_hour": MICRO_USD_PER_HOUR,
            "prosody_extra_micro_usd_per_hour": PROSODY_EXTRA_MICRO_USD_PER_HOUR,
            "prosody_locales": list(PROSODY_LOCALES),
        },
        {
            "id": "anthropic",
            "configured": bool(s.anthropic_api_key),
            "key_last4": _last4(s.anthropic_api_key),
            "role": role("anthropic"),
            "model": s.anthropic_model,
        },
        {
            "id": "deepseek",
            "configured": bool(s.deepseek_api_key),
            "key_last4": _last4(s.deepseek_api_key),
            "role": role("deepseek"),
            "model": s.deepseek_model,
        },
    ]


@router.get("", response_model=ProvidersOut)
def list_providers(db: Session = Depends(get_session)):
    seen = {h.provider: h for h in db.scalars(select(ProviderHealth))}
    out = []
    for p in _describe(get_settings()):
        h = seen.get(p["id"])
        times = {n: getattr(h, n) for n in ("last_ok_at", "last_error_at", "last_error_code")} if h else {}
        out.append(ProviderOut(**p, **times))
    return ProvidersOut(providers=out)


def build_client(provider: ProviderId, s: Settings):
    """The same client the worker uses, so the test proves the same key, region, model and parameters."""
    if provider == "azure_speech":
        return AzurePronunciationProvider(s.azure_speech_key, s.azure_speech_region, timeout=10.0)
    if provider == "anthropic":
        return AnthropicFeedbackClient.from_settings(s)
    return DeepSeekFeedbackClient.from_settings(s)


@router.post(
    "/{provider}/test",
    response_model=ProviderTestOut,
    responses={409: {"description": "No key on this server"}, 429: {"description": "Tested less than a minute ago"}},
)
def test_provider(provider: ProviderId, db: Session = Depends(get_session)):
    """One smallest real call (a fraction of a cent, charged to no tenant)."""
    s = get_settings()
    if not next(p["configured"] for p in _describe(s) if p["id"] == provider):
        raise HTTPException(409, "provider not configured")
    if not health.claim_test(db, provider):
        raise HTTPException(429, "tested less than a minute ago", headers={"Retry-After": "60"})
    code = None
    try:
        cost = build_client(provider, s).ping()
    except (FeedbackError, ProviderError) as exc:
        code, cost = exc.code or "error", exc.cost_micro_usd
    health.record(provider, code)
    uncharged.record(provider, "connection_test", cost)
    return ProviderTestOut(ok=code is None, code=code, checked_at=datetime.now(UTC))

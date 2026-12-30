"""Provider status and connection test for the Control Plane. Never returns a key: at most its last 4 characters."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, union_all
from sqlalchemy.orm import Session

from speaking_reviewer import balances, health, runtime, uncharged
from speaking_reviewer.api.billing import ProviderBalance, balance_out
from speaking_reviewer.api.deps import require_admin
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.feedback.deepseek import FeedbackError
from speaking_reviewer.feedback.service import BUILDERS
from speaking_reviewer.locales import PROSODY_LOCALES
from speaking_reviewer.models import Assessment, AssessmentStatus, ProviderHealth, Reference
from speaking_reviewer.providers.azure_free import HEALTH, MS_PER_MIN, REST_SECONDS, throttled_24h, used_ms
from speaking_reviewer.providers.base import ProviderError, ProviderWaitError
from speaking_reviewer.providers.registry import azure_provider

router = APIRouter(prefix="/admin/providers", dependencies=[Depends(require_admin)], tags=["admin"])

ProviderId = Literal["azure_speech", "anthropic", "deepseek", "openai"]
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
    # Azure's free tier; null for the others and when only the paid tier is set up.
    tier: Literal["F0", "S0"] | None = None  # in use now; always set on azure_speech
    tier_setting: Literal["F0", "S0", "auto"] | None = None
    free_cap_ms: int | None = None  # Microsoft's monthly allowance
    free_guard_ms: int | None = None  # where we stop: S0 takes over (auto) or recordings wait (F0)
    free_used_ms: int | None = None  # this calendar month in UTC
    throttled_24h: int | None = None
    free_error_code: str | None = None  # why F0's last call failed; null once one works again
    free_error_at: datetime | None = None
    last_ok_at: datetime | None = None
    last_error_at: datetime | None = None
    last_error_code: str | None = None
    throttled_since: datetime | None = None  # it has answered 429 since then and recordings wait; null = no
    waiting: int | None = None  # azure_speech only: recordings Azure could not take yet, for any reason
    waiting_since: datetime | None = None  # when the oldest of them came in


class ProvidersOut(BaseModel):
    service_state: Literal["on", "paused"]  # paused: recordings wait on purpose, no provider is to blame
    providers: list[ProviderOut]


class ReportedCost(BaseModel):
    month: date  # its first day; a UTC month
    amount: str  # dollars, a decimal string
    currency: str
    data_until: datetime  # later usage is not in it yet
    read_at: datetime


class ProviderMoney(BaseModel):
    id: ProviderId
    billing: Literal["prepaid", "postpaid"]
    balance: ProviderBalance | None = None  # the same object as in /admin/reports/provider-spend
    granted: str | None = None  # the part of the balance that is free credit
    topped_up: str | None = None
    reported_costs: list[ReportedCost] = []  # the provider's own report, newest month first


class BalancesOut(BaseModel):
    providers: list[ProviderMoney]


class ProviderTestOut(BaseModel):
    ok: bool
    code: str | None
    checked_at: datetime


def _last4(key: str) -> str | None:
    return key[-4:] if len(key) >= MIN_KEY_FOR_LAST4 else None


def _describe(s: Settings) -> list[dict]:
    chain = s.ai_chain()

    def role(name: str) -> str:
        return "off" if name not in chain else "primary" if chain[0] == name else "fallback"

    free, paid = s.azure_speech_tier != "S0", s.azure_speech_tier != "F0"
    has_keys = (s.azure_speech_key_free or not free) and (s.azure_speech_key or not paid)
    return [
        {
            "id": "azure_speech",
            "configured": bool(has_keys and s.azure_speech_region),
            "key_last4": _last4(s.azure_speech_key if paid else s.azure_speech_key_free),
            "tier_setting": s.azure_speech_tier,
            "role": "primary" if s.provider.lower() == "azure" else "off",
            "region": s.azure_speech_region or None,
            "price_micro_usd_per_hour": s.azure_price_per_hour_micro_usd,
            "prosody_extra_micro_usd_per_hour": s.azure_prosody_extra_per_hour_micro_usd,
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
        {
            "id": "openai",
            "configured": bool(s.openai_api_key),
            "key_last4": _last4(s.openai_api_key),
            "role": role("openai"),
            "model": s.openai_model,
        },
    ]


def _free_tier(db: Session, s: Settings, free: ProviderHealth | None) -> dict:
    if s.azure_speech_tier == "S0":
        return {"tier": "S0"}
    code = at = None
    if free and free.last_error_at and not (free.last_ok_at and free.last_ok_at > free.last_error_at):
        code, at = free.last_error_code, free.last_error_at
    resting = at is not None and at > datetime.now(UTC) - timedelta(seconds=REST_SECONDS)
    refused = code in ("auth", "no_credit") or (code == "rate_limited" and resting)
    guard, used = s.azure_free_guard_minutes * MS_PER_MIN, used_ms(db)
    return {
        "tier": "S0" if s.azure_speech_tier == "auto" and (used >= guard or refused) else "F0",
        "free_error_code": code,
        "free_error_at": at,
        "free_cap_ms": s.azure_free_cap_minutes * MS_PER_MIN,
        "free_guard_ms": guard,
        "free_used_ms": used,
        "throttled_24h": throttled_24h(db),
    }


@router.get("", response_model=ProvidersOut)
def list_providers(db: Session = Depends(get_session)):
    seen = {h.provider: h for h in db.scalars(select(ProviderHealth))}
    out = []
    s = runtime.read(db, get_settings()).settings  # the roles follow the panel's order at once
    for p in _describe(s):
        if p["id"] == "openai" and not s.uses_openai:
            continue  # an older panel refuses a list with an id it does not know: show it only once it is used
        if p["id"] == "azure_speech":
            p |= _free_tier(db, s, seen.get(HEALTH))
            held = union_all(
                *(
                    select(m.created_at).where(m.status == AssessmentStatus.QUEUED, m.waiting)
                    for m in (Assessment, Reference)
                )
            ).subquery()
            waiting = select(func.count(), func.min(held.c.created_at))
            p["waiting"], p["waiting_since"] = db.execute(waiting).one()
        h = seen.get(p["id"])
        times = (
            {n: getattr(h, n) for n in ("last_ok_at", "last_error_at", "last_error_code", "throttled_since")}
            if h
            else {}
        )
        out.append(ProviderOut(**p, **times))
    return ProvidersOut(service_state=s.service_state, providers=out)


@router.get("/balances", response_model=BalancesOut)
def list_balances(db: Session = Depends(get_session)):
    """What the providers themselves say: DeepSeek's balance, Anthropic's cost report (with an Admin key)."""
    s = runtime.read(db, get_settings()).settings
    deepseek = balances.latest(db).get("deepseek")
    costs = [
        ReportedCost(
            month=c.month,
            amount=format(Decimal(c.amount_cents) / 100, "f"),
            currency=c.currency,
            data_until=c.data_until,
            read_at=c.read_at,
        )
        for c in balances.latest_costs(db)
    ]
    openai = [ProviderMoney(id="openai", billing="prepaid")] if s.uses_openai else []
    return BalancesOut(
        providers=[
            ProviderMoney(id="azure_speech", billing="postpaid"),
            ProviderMoney(id="anthropic", billing="prepaid", reported_costs=costs),
            ProviderMoney(
                id="deepseek",
                billing="prepaid",
                balance=balance_out(deepseek),
                granted=deepseek and deepseek.granted,
                topped_up=deepseek and deepseek.topped_up,
            ),
            *openai,
        ]
    )


def build_client(provider: ProviderId, s: Settings):
    """The same client the worker uses, so the test proves the same key, region, model and parameters."""
    if provider == "azure_speech":
        return azure_provider(s, timeout=10.0)
    return BUILDERS[provider](s)


@router.post(
    "/{provider}/test",
    response_model=ProviderTestOut,
    responses={409: {"description": "No key on this server"}, 429: {"description": "Tested less than a minute ago"}},
)
def test_provider(provider: ProviderId, db: Session = Depends(get_session)):
    """One smallest real call (a fraction of a cent, charged to no tenant)."""
    s = runtime.read(db, get_settings()).settings  # the model in use now
    if not next(p["configured"] for p in _describe(s) if p["id"] == provider):
        raise HTTPException(409, "provider not configured")
    if not health.claim_test(db, provider):
        raise HTTPException(429, "tested less than a minute ago", headers={"Retry-After": "60"})
    code = None
    try:
        cost = build_client(provider, s).ping()
    except (FeedbackError, ProviderError) as exc:
        waiting = isinstance(exc, ProviderWaitError) and exc.code is None  # no free place or minutes: nothing was asked
        code, cost = "waiting" if waiting else exc.code or "error", exc.cost_micro_usd
    if code != "waiting":
        health.record(provider, code)
    uncharged.record(provider, "connection_test", cost)
    if code is None:
        balances.read_soon(db, provider)
    return ProviderTestOut(ok=code is None, code=code, checked_at=datetime.now(UTC))

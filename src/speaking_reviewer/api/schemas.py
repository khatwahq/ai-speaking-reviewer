import uuid
from datetime import date, datetime
from typing import Annotated, Self

from fastapi import Header
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from speaking_reviewer.models import ExtraStatus, TenantStatus

MAX_MINUTES = 10_000_000
PACK_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,64}$"

IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


# The Control Plane's reference of the person who made the change.
ChangedBy = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


def _prosody_change_is_named(body):
    """Prosody costs money, so nobody switches it anonymously. Creating a tenant with it off changes nothing."""
    sent = body.prosody_enabled if isinstance(body, TenantCreate) else body.prosody_enabled is not None
    if sent and body.changed_by is None:
        raise ValueError("changed_by is required with prosody_enabled")
    return body


class TenantCreate(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=200)
    cycle_day: int = Field(default=1, ge=1, le=31)
    pool_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    default_student_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    prosody_enabled: StrictBool = False
    changed_by: ChangedBy | None = None  # required with prosody_enabled

    _named = model_validator(mode="after")(_prosody_change_is_named)


class TenantUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: TenantStatus | None = None
    cycle_day: int | None = Field(default=None, ge=1, le=31)
    pool_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    default_student_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    prosody_enabled: StrictBool | None = None
    changed_by: ChangedBy | None = None  # required with prosody_enabled

    _named = model_validator(mode="after")(_prosody_change_is_named)


class TenantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    slug: str
    name: str
    status: TenantStatus
    cycle_day: int
    pool_ms: int
    default_student_ms: int
    prosody_enabled: bool
    created_at: datetime


class KeyCreate(BaseModel):
    label: str = Field(default="", max_length=100)


class KeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    label: str
    prefix: str
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime


class KeyCreated(KeyOut):
    key: str  # shown once; only a hash is stored


class StandingOut(BaseModel):
    cycle_start: date
    tenant_limit_ms: int
    tenant_used_ms: int
    tenant_remaining_ms: int
    student_limit_ms: int | None = None
    student_used_ms: int | None = None
    student_remaining_ms: int | None = None
    student_extra_ms: int | None = None  # extra minutes of this cycle, already inside student_limit_ms


class StudentStandingOut(BaseModel):
    student_ref: str
    student_limit_ms: int
    student_used_ms: int
    student_remaining_ms: int
    student_extra_ms: int


class StudentsStandingOut(BaseModel):
    cycle_start: date
    tenant_limit_ms: int
    tenant_used_ms: int
    tenant_remaining_ms: int
    results: list[StudentStandingOut]


class DefaultStudentLimitOut(BaseModel):
    minutes: int
    default_student_ms: int


class StudentExtraIn(BaseModel):
    minutes: int = Field(ge=0, le=MAX_MINUTES)


class StudentLimitIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)


class ExtraRequestIn(BaseModel):
    """Either `minutes`, or `pack_id` (minutes and price then come from the tenant's pack)."""

    minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    pack_id: str | None = Field(default=None, pattern=PACK_ID_PATTERN)
    note: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _something_asked(self) -> Self:
        if self.minutes is None and self.pack_id is None:
            raise ValueError("minutes or pack_id is required")
        return self


class ExtraRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    tenant_id: uuid.UUID
    ms: int
    status: ExtraStatus
    note: str
    cycle_start: date | None
    created_at: datetime
    decided_at: datetime | None
    pack_id: str | None
    price_minor: int | None
    currency: str | None


class AdminExtraRequestOut(ExtraRequestOut):
    decided_by: str | None


class DecisionIn(BaseModel):
    decided_by: str | None = Field(default=None, min_length=1, max_length=128)
    expected_cycle_start: date | None = None  # approve only: 409 if the tenant's cycle has moved on


class UsageSummary(BaseModel):
    cycle_start: date
    attempts: int
    billed_ms: int
    deepseek_tokens_cached: int
    deepseek_tokens_uncached: int
    deepseek_tokens_out: int  # DeepSeek attempts only; the feedback_* totals below cover every provider
    feedback_tokens_in: int
    feedback_tokens_cached: int
    feedback_tokens_out: int
    cost_micro_usd: int
    storage_bytes: int


class LocaleOut(BaseModel):
    locale: str  # BCP-47 code to send as `locale`
    language: str  # English name of the language
    label: str  # for a dropdown, e.g. "French (France)"


class LocalesOut(BaseModel):
    default: str
    locales: list[LocaleOut]

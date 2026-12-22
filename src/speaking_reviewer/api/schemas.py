import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

from speaking_reviewer.models import ExtraStatus, TenantStatus

MAX_MINUTES = 10_000_000


class TenantCreate(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=200)
    cycle_day: int = Field(default=1, ge=1, le=31)
    pool_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    default_student_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)


class TenantUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: TenantStatus | None = None
    cycle_day: int | None = Field(default=None, ge=1, le=31)
    pool_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)
    default_student_minutes: int | None = Field(default=None, gt=0, le=MAX_MINUTES)


class TenantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    slug: str
    name: str
    status: TenantStatus
    cycle_day: int
    pool_ms: int
    default_student_ms: int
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


class StudentLimitIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)


class ExtraRequestIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)
    note: str = Field(default="", max_length=500)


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


class UsageSummary(BaseModel):
    cycle_start: date
    attempts: int
    billed_ms: int
    deepseek_tokens_cached: int
    deepseek_tokens_uncached: int
    deepseek_tokens_out: int
    cost_micro_usd: int
    storage_bytes: int


class PackIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)
    price_usd_cents: int = Field(ge=0, le=100_000_000)


class PacksPut(BaseModel):
    packs: list[PackIn] = Field(max_length=20)


class PackOut(PackIn):
    pass


class TenantOutLite(BaseModel):
    default_student_ms: int
    pool_ms: int


class DefaultAllowanceIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)


class StudentExtraIn(BaseModel):
    minutes: int = Field(gt=0, le=MAX_MINUTES)


class BulkQuotaIn(BaseModel):
    student_refs: list[str] = Field(min_length=1, max_length=1000)


class StudentStandingOut(StandingOut):
    student_ref: str


class BulkQuotaOut(BaseModel):
    cycle_start: date
    tenant_limit_ms: int
    tenant_used_ms: int
    tenant_remaining_ms: int
    students: list[StudentStandingOut]

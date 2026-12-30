"""Schema. Durations are stored in integer milliseconds, money in integer micro-USD (1e-6 USD)."""

import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from speaking_reviewer.db import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class TenantStatus(enum.StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class ExtraStatus(enum.StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (CheckConstraint("cycle_day BETWEEN 1 AND 31", name="ck_tenant_cycle_day"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[TenantStatus] = mapped_column(Enum(TenantStatus, native_enum=False), default=TenantStatus.ACTIVE)
    # Monthly cycle starts on the client's activation day (1-31); in shorter months it renews on the last day.
    cycle_day: Mapped[int] = mapped_column(Integer, default=1)
    pool_ms: Mapped[int] = mapped_column(BigInteger)
    default_student_ms: Mapped[int] = mapped_column(BigInteger)
    # Paid Azure add-on, off unless Khatwa turns it on for this tenant. Applies to attempts submitted from then on.
    prosody_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TenantSettingChange(Base):
    """Who changed which setting of a tenant, and when. Append only (a database trigger refuses the rest)."""

    __tablename__ = "tenant_setting_changes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    setting: Mapped[str] = mapped_column(String(64))
    old_value: Mapped[str] = mapped_column(String(200))
    new_value: Mapped[str] = mapped_column(String(200))
    changed_by: Mapped[str] = mapped_column(String(128))  # the Control Plane's user reference, or "tenant-api"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_api_keys_idempotency"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    label: Mapped[str] = mapped_column(String(100), default="")
    prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StudentLimit(Base):
    """Per-student override of the tenant default (the teacher gives a student more or fewer minutes)."""

    __tablename__ = "student_limits"
    __table_args__ = (UniqueConstraint("tenant_id", "student_ref"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    student_ref: Mapped[str] = mapped_column(String(128))  # opaque id from the LMS, never personal data
    limit_ms: Mapped[int] = mapped_column(BigInteger)


class StudentExtra(Base):
    """Extra minutes the teacher gives one student, for one billing cycle only. Never adds to the tenant pool."""

    __tablename__ = "student_extras"
    __table_args__ = (
        UniqueConstraint("tenant_id", "student_ref", "cycle_start"),
        CheckConstraint("extra_ms >= 0", name="ck_student_extra_not_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    student_ref: Mapped[str] = mapped_column(String(128))
    cycle_start: Mapped[date] = mapped_column(Date)
    extra_ms: Mapped[int] = mapped_column(BigInteger)


class ExtraRequest(Base):
    """A tenant asks for more minutes this cycle. Stays pending until the Control Plane approves it."""

    __tablename__ = "extra_requests"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_extra_requests_idempotency"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    ms: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[ExtraStatus] = mapped_column(Enum(ExtraStatus, native_enum=False), default=ExtraStatus.PENDING)
    note: Mapped[str] = mapped_column(String(500), default="")
    # Set on approval: the extra minutes are valid for this cycle only (no rollover).
    cycle_start: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(128))  # opaque Control Plane user id
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    # Set when the request names a pack: the price as it was at request time (minor units, e.g. cents).
    pack_id: Mapped[str | None] = mapped_column(String(64))
    price_minor: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(String(3))


class TenantPacks(Base):
    """The extra-minute packs and prices of one tenant, replaced as a whole under a version number."""

    __tablename__ = "tenant_packs"

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    packs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)  # [{id, minutes, price_minor}]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MinuteGrant(Base):
    """Minutes added by Khatwa without a teacher request. Valid for one cycle, like an approved extra request."""

    __tablename__ = "minute_grants"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_minute_grants_idempotency"),
        CheckConstraint("ms > 0", name="ck_grant_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    ms: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(String(500))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    cycle_start: Mapped[date] = mapped_column(Date)
    granted_by: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UsageEntry(Base):
    """The usage ledger: one row per assessed attempt, and one per teacher's recording (kind "reference", no student).
    Unique (tenant, idempotency_key) means one charge only. The client's minutes and our costs add up every row; a count
    of attempts or students, and the whole activity report, only the attempts.

    Append only: a database trigger refuses UPDATE, DELETE and TRUNCATE. To correct a client's minutes, add a grant."""

    __tablename__ = "usage_ledger"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key"),
        CheckConstraint("billed_ms > 0", name="ck_ledger_positive"),
        CheckConstraint("cost_micro_usd >= 0", name="ck_ledger_cost_not_negative"),
        CheckConstraint(
            "speech_cost_micro_usd >= 0 AND feedback_cost_micro_usd >= 0 AND deepseek_tokens_cached >= 0 "
            "AND deepseek_tokens_uncached >= 0 AND deepseek_tokens_out >= 0 AND feedback_tokens_in >= 0 "
            "AND feedback_tokens_cached >= 0 AND feedback_tokens_out >= 0",
            name="ck_ledger_parts_not_negative",
        ),
        CheckConstraint(
            "kind IN ('attempt', 'reference') AND (kind = 'reference') = (student_ref IS NULL)", name="ck_ledger_kind"
        ),
        Index("ix_ledger_cycle", "tenant_id", "cycle_start", "student_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    # Reports of students and attempts count "attempt" only; minutes and costs count every row.
    kind: Mapped[str] = mapped_column(String(16), default="attempt", server_default="attempt")
    student_ref: Mapped[str | None] = mapped_column(String(128))  # NULL for a reference
    idempotency_key: Mapped[str] = mapped_column(String(128))
    cycle_start: Mapped[date] = mapped_column(Date)
    billed_ms: Mapped[int] = mapped_column(BigInteger)  # assessed (trimmed) audio only
    # True when this already-assessed attempt pushed usage past a limit (allowed; the provider cost is spent).
    over_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    pool_ms: Mapped[int | None] = mapped_column(BigInteger)  # tenant pool at charge time, for past-cycle reports
    provider: Mapped[str] = mapped_column(String(32), default="")
    # Measurements from day one.
    deepseek_tokens_cached: Mapped[int] = mapped_column(Integer, default=0)
    deepseek_tokens_uncached: Mapped[int] = mapped_column(Integer, default=0)
    deepseek_tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    # The same, for whichever feedback provider answered (anthropic / deepseek / template). tokens_in = input tokens
    # billed at the full rate; the deepseek_* columns above stay filled for DeepSeek attempts only.
    feedback_provider: Mapped[str] = mapped_column(String(32), default="", server_default="")
    feedback_tokens_in: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    feedback_tokens_cached: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    feedback_tokens_out: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0)  # the total
    # Its two parts. NULL = recorded before the split existed: unknown, reported as unsplit, never guessed.
    speech_cost_micro_usd: Mapped[int | None] = mapped_column(BigInteger)
    feedback_cost_micro_usd: Mapped[int | None] = mapped_column(BigInteger)
    storage_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    prosody_used: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )  # charged at the higher rate
    # NULL = recorded before these existed. The version names the prices the cost was computed with (setting_versions).
    feedback_model: Mapped[str | None] = mapped_column(String(100))
    settings_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProviderHealth(Base):
    """Last outcome of the real calls to one outside provider (see health.py). One row per provider."""

    __tablename__ = "provider_health"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)  # azure_speech / anthropic / deepseek
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(32))
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set while the provider answers 429, for all workers together; cleared by the next call that works.
    throttled_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    throttle_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How often the panel tried a new model in the hour that began at model_checks_from (each try is a paid call).
    model_checks_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    model_checks: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class UnchargedSpend(Base):
    """A provider call we paid for and charged to no client (see uncharged.py). Append only, by a database trigger."""

    __tablename__ = "uncharged_spend"
    __table_args__ = (CheckConstraint("micro_usd > 0", name="ck_uncharged_positive"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(32))  # connection_test / model_check / failed_call / dropped_result
    micro_usd: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AzureFreeUsage(Base):
    """Audio time sent to Azure's free tier (see providers/azure_free.py). Append only, by a database trigger.

    reserved: +ms before each call. throttled (429) / refused (key or quota): -ms, Azure did no work."""

    __tablename__ = "azure_free_usage"
    __table_args__ = (Index("ix_azure_free_usage_created_at", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String(16))
    ms: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProviderBalance(Base):
    """What a provider said our prepaid balance was (see balances.py). Append only, by a database trigger."""

    __tablename__ = "provider_balances"
    __table_args__ = (Index("ix_provider_balances_latest", "provider", "read_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(3))
    # Decimal strings exactly as the provider wrote them. total = granted (free credit) + topped_up.
    total: Mapped[str] = mapped_column(String(32))
    granted: Mapped[str] = mapped_column(String(32))
    topped_up: Mapped[str] = mapped_column(String(32))
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SettingVersion(Base):
    """What the panel changed (runtime.py): the newest row is the state. Append only, by a database trigger."""

    __tablename__ = "setting_versions"
    __table_args__ = (CheckConstraint("version > 0", name="ck_setting_version_positive"),)

    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    changed_by: Mapped[str] = mapped_column(String(128))  # the Control Plane's user reference
    changes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)  # [{name, before, after}]; null = the .env default
    overrides: Mapped[dict[str, Any]] = mapped_column(JSONB)  # everything set by the panel after this change


class ProviderCostReport(Base):
    """What the provider's own report said one UTC month cost us (see balances.py). Append only, by a trigger."""

    __tablename__ = "provider_cost_reports"
    __table_args__ = (Index("ix_provider_cost_reports_latest", "provider", "month", "read_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(32))
    month: Mapped[date] = mapped_column(Date)  # its first day
    amount_cents: Mapped[str] = mapped_column(String(32))  # a decimal string
    currency: Mapped[str] = mapped_column(String(3))
    data_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # later usage is not in it yet
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProviderReading(Base):
    """When each reading of balances.py is next due, shared by all workers. A schedule, not a record."""

    __tablename__ = "provider_readings"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    next_try_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AssessmentStatus(enum.StrEnum):
    QUEUED = "queued"  # waiting (also: waiting for a retry after a provider problem)
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"  # gave up after the retries; never charged


class Assessment(Base):
    """One speaking attempt and its job state. The queue is this table (claimed with FOR UPDATE SKIP LOCKED)."""

    __tablename__ = "assessments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "attempt_id"),  # the LMS attempt id: submitting twice never creates two jobs
        Index("ix_assessment_queue", "status", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_ref: Mapped[str] = mapped_column(String(128))
    attempt_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[AssessmentStatus] = mapped_column(
        Enum(AssessmentStatus, native_enum=False), default=AssessmentStatus.QUEUED
    )
    reference_text: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(16), default="en-US")
    # Decided at submission (tenant setting + locale), so a retry is assessed and charged the same way.
    prosody: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    criteria: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    # The teacher's marks and word notes, or {"error": code} when they could not be used (rhythm_marks.py).
    rhythm: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Recording metadata (the file itself lives in audio storage under audio_path).
    audio_path: Mapped[str] = mapped_column(String(300))
    audio_bytes: Mapped[int] = mapped_column(BigInteger)
    audio_sha256: Mapped[str] = mapped_column(String(64))
    content_type: Mapped[str] = mapped_column(String(100), default="")
    runs: Mapped[int] = mapped_column(Integer, default=0)  # claims so far; only ever grows (it identifies the claim)
    # Claims that ended because the provider refused our credentials: they do not count towards MAX_RUNS.
    free_runs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The provider could not take the last try (no free minutes, a 429, a refused key): the panel counts these.
    waiting: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    label = "assessment"  # for the log

    @property
    def ledger_key(self) -> str:
        return self.attempt_id


class Reference(Base):
    """A teacher's recording of a text and its job state: a queue like Assessment, served after it (jobs.py)."""

    __tablename__ = "pronunciation_references"
    __table_args__ = (
        UniqueConstraint("tenant_id", "reference_id"),
        Index("ix_reference_queue", "status", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    reference_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[AssessmentStatus] = mapped_column(
        Enum(AssessmentStatus, native_enum=False), default=AssessmentStatus.QUEUED
    )
    reference_text: Mapped[str] = mapped_column(Text)
    locale: Mapped[str] = mapped_column(String(16))
    audio_path: Mapped[str] = mapped_column(String(300))
    audio_bytes: Mapped[int] = mapped_column(BigInteger)
    audio_sha256: Mapped[str] = mapped_column(String(64))
    audio_ms: Mapped[int] = mapped_column(BigInteger)  # of the file as it was sent
    # The job state: the same columns as in Assessment, with the same meaning.
    runs: Mapped[int] = mapped_column(Integer, default=0)
    free_runs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    waiting: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    label = "reference"

    @property
    def student_ref(self) -> None:
        """The client's pool pays, no student."""

    @property
    def ledger_key(self) -> str:
        return f"reference/{self.id}"  # an attempt_id has no "/", so the two never meet in the ledger

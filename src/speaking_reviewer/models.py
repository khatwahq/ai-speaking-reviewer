"""Schema. Durations are stored in integer milliseconds, money in integer micro-USD (1e-6 USD)."""

import enum
import uuid
from datetime import date, datetime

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
    UniqueConstraint,
    func,
)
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
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    label: Mapped[str] = mapped_column(String(100), default="")
    prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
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


class ExtraRequest(Base):
    """A tenant asks for more minutes this cycle. Stays pending until the Control Plane approves it."""

    __tablename__ = "extra_requests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    ms: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[ExtraStatus] = mapped_column(Enum(ExtraStatus, native_enum=False), default=ExtraStatus.PENDING)
    note: Mapped[str] = mapped_column(String(500), default="")
    # Set on approval: the extra minutes are valid for this cycle only (no rollover).
    cycle_start: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UsageEntry(Base):
    """The usage ledger: one row per assessed attempt. Unique (tenant, idempotency_key) means one charge only."""

    __tablename__ = "usage_ledger"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key"),
        CheckConstraint("billed_ms > 0", name="ck_ledger_positive"),
        Index("ix_ledger_cycle", "tenant_id", "cycle_start", "student_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    student_ref: Mapped[str] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    cycle_start: Mapped[date] = mapped_column(Date)
    billed_ms: Mapped[int] = mapped_column(BigInteger)  # assessed (trimmed) audio only
    # True when this already-assessed attempt pushed usage past a limit (allowed; the provider cost is spent).
    over_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(32), default="")
    # Measurements from day one.
    deepseek_tokens_cached: Mapped[int] = mapped_column(Integer, default=0)
    deepseek_tokens_uncached: Mapped[int] = mapped_column(Integer, default=0)
    deepseek_tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0)
    storage_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

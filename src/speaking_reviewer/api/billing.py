"""Packs and prices, manual minute grants, and the usage report for the Control Plane.

Money is an integer in minor units with a currency (`price_minor` + `currency`); provider cost stays in micro-USD.
"""

import uuid
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, available_timezones

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Date, cast, func, literal, select, union_all
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from speaking_reviewer import balances, ledger, runtime
from speaking_reviewer.api.admin import MS_PER_MIN, _tenant
from speaking_reviewer.api.deps import current_tenant, require_admin
from speaking_reviewer.api.schemas import MAX_MINUTES, PACK_ID_PATTERN
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import (
    ExtraRequest,
    ExtraStatus,
    MinuteGrant,
    Tenant,
    TenantPacks,
    UnchargedSpend,
    UsageEntry,
)

admin_router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])
tenant_router = APIRouter(prefix="/v1", tags=["tenant"])

Currency = Literal["USD"]
MAX_PRICE_MINOR = 1_000_000_000_000
MAX_PACKS = 20
MAX_REPORT_DAYS = 400
MAX_SPEND_DAYS = 62
ATTEMPT = UsageEntry.kind == "attempt"  # a student's; the other kind is a teacher's recording (reference)


class Pack(BaseModel):
    id: str = Field(pattern=PACK_ID_PATTERN)
    minutes: int = Field(strict=True, gt=0, le=MAX_MINUTES)
    price_minor: int = Field(strict=True, ge=0, le=MAX_PRICE_MINOR)


class PacksOut(BaseModel):
    version: int
    currency: Currency
    packs: list[Pack]


class PacksIn(BaseModel):
    version: int = Field(strict=True, ge=0)  # the version being replaced (0 = none yet)
    currency: Currency = "USD"
    packs: list[Pack] = Field(max_length=MAX_PACKS)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        if len({p.id for p in self.packs}) != len(self.packs):
            raise ValueError("pack ids must be unique")
        return self


def _packs_out(row: TenantPacks | None) -> PacksOut:
    if row is None:
        return PacksOut(version=0, currency="USD", packs=[])
    return PacksOut(version=row.version, currency=row.currency, packs=row.packs)


@admin_router.get("/tenants/{tenant_id}/packs", response_model=PacksOut)
def get_packs(tenant_id: uuid.UUID, db: Session = Depends(get_session)):
    _tenant(db, tenant_id)
    return _packs_out(db.get(TenantPacks, tenant_id))


@admin_router.put("/tenants/{tenant_id}/packs", response_model=PacksOut)
def put_packs(tenant_id: uuid.UUID, body: PacksIn, db: Session = Depends(get_session)):
    _tenant(db, tenant_id, lock=True)  # serialises writers, so the version check holds
    row = db.get(TenantPacks, tenant_id)
    current = row.version if row else 0
    if body.version != current:
        raise HTTPException(409, f"stale version: current is {current}")
    if row is None:
        row = TenantPacks(tenant_id=tenant_id)
        db.add(row)
    row.version = current + 1
    row.currency = body.currency
    row.packs = [p.model_dump() for p in body.packs]
    db.commit()
    return _packs_out(row)


@tenant_router.get("/packs", response_model=PacksOut)
def my_packs(tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    return _packs_out(db.get(TenantPacks, tenant.id))


class GrantIn(BaseModel):
    minutes: int = Field(strict=True, gt=0, le=MAX_MINUTES)
    reason: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=1, max_length=128)
    decided_by: str | None = Field(default=None, min_length=1, max_length=128)
    expected_cycle_start: date | None = None


class GrantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    tenant_id: uuid.UUID
    ms: int
    reason: str
    idempotency_key: str
    cycle_start: date
    granted_by: str | None
    created_at: datetime


@admin_router.post("/tenants/{tenant_id}/grants", response_model=GrantOut, status_code=201)
def grant_minutes(tenant_id: uuid.UUID, body: GrantIn, response: Response, db: Session = Depends(get_session)):
    """Add minutes to the current cycle. A repeat of the same key answers 200 with the first grant."""
    tenant = _tenant(db, tenant_id, lock=True)
    existing = db.scalar(
        select(MinuteGrant).where(
            MinuteGrant.tenant_id == tenant_id, MinuteGrant.idempotency_key == body.idempotency_key
        )
    )
    if existing is not None:
        if (existing.ms, existing.reason) != (body.minutes * MS_PER_MIN, body.reason):
            raise HTTPException(409, "idempotency key reused with a different request")
        response.status_code = 200
        return existing
    start = ledger.standing(db, tenant).cycle_start
    if body.expected_cycle_start not in (None, start):
        raise HTTPException(409, f"cycle moved: current cycle starts {start.isoformat()}")
    grant = MinuteGrant(
        tenant_id=tenant_id,
        ms=body.minutes * MS_PER_MIN,
        reason=body.reason,
        idempotency_key=body.idempotency_key,
        cycle_start=start,
        granted_by=body.decided_by,
    )
    db.add(grant)
    db.commit()
    return grant


class UsageTotals(BaseModel):
    attempts: int = 0
    billed_ms: int = 0
    extra_ms: int = 0  # approved extra requests
    grant_ms: int = 0  # manual grants
    cost_micro_usd: int = 0
    storage_bytes: int = 0
    pack_amount_minor: int = 0  # approved requests that named a pack
    currency: Currency = "USD"


class UsageRow(UsageTotals):
    tenant_id: uuid.UUID
    slug: str
    cycle_start: date
    pool_ms: int


class UsageReport(BaseModel):
    from_date: date = Field(serialization_alias="from")
    to_date: date = Field(serialization_alias="to")
    rows: list[UsageRow]
    totals: UsageTotals


@admin_router.get("/reports/usage", response_model=UsageReport)
def usage_report(
    from_date: Annotated[date, Query(alias="from")],
    to_date: Annotated[date, Query(alias="to")],
    tenant_id: uuid.UUID | None = None,
    db: Session = Depends(get_session),
):
    """One row per tenant and cycle that has usage or added minutes, for cycles starting in [from, to].

    `pool_ms` is the pool at the cycle's last charge; a cycle without charges shows the tenant's pool today.
    """
    if not timedelta(0) <= to_date - from_date <= timedelta(days=MAX_REPORT_DAYS):
        raise HTTPException(422, f"'to' must be 0-{MAX_REPORT_DAYS} days after 'from'")

    def grouped(model, *columns, where=()):
        q = (
            select(model.tenant_id, model.cycle_start, *columns)
            .where(model.cycle_start.between(from_date, to_date), *where)
            .group_by(model.tenant_id, model.cycle_start)
        )
        if tenant_id is not None:
            q = q.where(model.tenant_id == tenant_id)
        return db.execute(q).mappings().all()

    cells: dict[tuple[uuid.UUID, date], dict[str, int]] = {}
    for found in (
        grouped(
            UsageEntry,
            func.count().filter(ATTEMPT).label("attempts"),  # the sums count references too
            func.sum(UsageEntry.billed_ms).label("billed_ms"),
            func.sum(UsageEntry.cost_micro_usd).label("cost_micro_usd"),
            func.sum(UsageEntry.storage_bytes).label("storage_bytes"),
        ),
        grouped(
            ExtraRequest,
            func.sum(ExtraRequest.ms).label("extra_ms"),
            func.coalesce(func.sum(ExtraRequest.price_minor), 0).label("pack_amount_minor"),
            where=(ExtraRequest.status == ExtraStatus.APPROVED,),
        ),
        grouped(MinuteGrant, func.sum(MinuteGrant.ms).label("grant_ms")),
    ):
        for record in found:
            cell = cells.setdefault((record["tenant_id"], record["cycle_start"]), {})
            cell.update({k: int(v) for k, v in record.items() if k not in ("tenant_id", "cycle_start")})

    pools = {
        (t, c): pool
        for t, c, pool in db.execute(
            select(UsageEntry.tenant_id, UsageEntry.cycle_start, UsageEntry.pool_ms)
            .where(UsageEntry.cycle_start.between(from_date, to_date), UsageEntry.pool_ms.is_not(None))
            .ext(distinct_on(UsageEntry.tenant_id, UsageEntry.cycle_start))
            .order_by(UsageEntry.tenant_id, UsageEntry.cycle_start, UsageEntry.created_at.desc())
        )
    }
    tenants = {t.id: t for t in db.scalars(select(Tenant).where(Tenant.id.in_({t for t, _ in cells})))}
    rows = [
        UsageRow(
            tenant_id=t,
            slug=tenants[t].slug,
            cycle_start=c,
            pool_ms=pools.get((t, c), tenants[t].pool_ms),
            **values,
        )
        for (t, c), values in cells.items()
    ]
    rows.sort(key=lambda r: (r.cycle_start, r.slug))
    totals = UsageTotals(
        **{name: sum(getattr(r, name) for r in rows) for name in UsageTotals.model_fields if name != "currency"}
    )
    return UsageReport(from_date=from_date, to_date=to_date, rows=rows, totals=totals)


class FeedbackCost(BaseModel):
    provider: str  # anthropic / deepseek / template: who was paid
    micro_usd: int


class ReferenceCosts(BaseModel):
    """The teachers' recordings, already inside the sums beside it: take them off for an average per attempt."""

    count: int = 0
    billed_ms: int = 0
    cost_micro_usd: int = 0


class CostTotals(BaseModel):
    """speech + every feedback part + unsplit = cost_micro_usd, always."""

    attempts: int = 0
    billed_ms: int = 0
    speech_micro_usd: int = 0
    feedback: list[FeedbackCost] = []
    unsplit_micro_usd: int = 0  # charged before the split was recorded: the parts are unknown
    cost_micro_usd: int = 0
    references: ReferenceCosts = Field(default_factory=ReferenceCosts)


class CostRow(CostTotals):
    tenant_id: uuid.UUID


class CostReport(BaseModel):
    from_date: date | None = Field(serialization_alias="from")
    to_date: date | None = Field(serialization_alias="to")
    rows: list[CostRow]
    totals: CostTotals


DAY_RANGE = {"ge": date(2000, 1, 1), "le": date(2100, 1, 1)}


def _cost_totals(records) -> CostTotals:
    out = CostTotals()
    feedback: dict[str, int] = {}
    for r in records:
        out.attempts += int(r["attempts"])
        out.billed_ms += int(r["billed_ms"])
        out.speech_micro_usd += int(r["speech"])
        out.cost_micro_usd += int(r["cost"])
        out.references.count += int(r["ref_count"])
        out.references.billed_ms += int(r["ref_ms"])
        out.references.cost_micro_usd += int(r["ref_cost"])
        if r["split_rows"]:
            feedback[r["feedback_provider"]] = feedback.get(r["feedback_provider"], 0) + int(r["feedback"])
    out.feedback = [FeedbackCost(provider=p, micro_usd=v) for p, v in sorted(feedback.items())]
    out.unsplit_micro_usd = out.cost_micro_usd - out.speech_micro_usd - sum(feedback.values())
    return out


@lru_cache
def _known_zones() -> frozenset[str]:
    return frozenset(available_timezones())


def _zone(tz: str) -> ZoneInfo:
    if tz not in _known_zones():  # some files Python opens as a zone ("posixrules") mean nothing to Postgres
        raise HTTPException(422, "unknown tz")
    return ZoneInfo(tz)


def _report_days(from_date: date, to_date: date, tz: str) -> ZoneInfo:
    zone = _zone(tz)
    if to_date < from_date:
        raise HTTPException(422, "'to' is before 'from'")
    if (to_date - from_date).days >= MAX_SPEND_DAYS:
        raise HTTPException(422, f"at most {MAX_SPEND_DAYS} days")
    return zone


@admin_router.get("/reports/costs", response_model=CostReport)
def cost_report(
    from_date: Annotated[date | None, Query(alias="from", **DAY_RANGE)] = None,
    to_date: Annotated[date | None, Query(alias="to", **DAY_RANGE)] = None,
    tz: Annotated[str, Query(max_length=64)] = "Africa/Cairo",
    db: Session = Depends(get_session),
):
    """What each tenant's attempts cost us, by provider, for the days [from, to] of the charge time in `tz`.

    Leave out `from` and/or `to` for an open range (both = lifetime).
    """
    zone = _zone(tz)
    if from_date and to_date and to_date < from_date:
        raise HTTPException(422, "'to' is before 'from'")
    q = select(
        UsageEntry.tenant_id,
        UsageEntry.feedback_provider,
        func.count().filter(ATTEMPT).label("attempts"),  # the sums count references too
        func.count(UsageEntry.feedback_cost_micro_usd).filter(ATTEMPT).label("split_rows"),  # a reference has none
        func.sum(UsageEntry.billed_ms).label("billed_ms"),
        func.coalesce(func.sum(UsageEntry.speech_cost_micro_usd), 0).label("speech"),
        func.coalesce(func.sum(UsageEntry.feedback_cost_micro_usd), 0).label("feedback"),
        func.sum(UsageEntry.cost_micro_usd).label("cost"),
        func.count().filter(~ATTEMPT).label("ref_count"),
        func.coalesce(func.sum(UsageEntry.billed_ms).filter(~ATTEMPT), 0).label("ref_ms"),
        func.coalesce(func.sum(UsageEntry.cost_micro_usd).filter(~ATTEMPT), 0).label("ref_cost"),
    ).group_by(UsageEntry.tenant_id, UsageEntry.feedback_provider)
    if from_date:
        q = q.where(UsageEntry.created_at >= datetime.combine(from_date, time.min, zone))
    if to_date:
        q = q.where(UsageEntry.created_at < datetime.combine(to_date + timedelta(days=1), time.min, zone))
    records = db.execute(q).mappings().all()
    by_tenant: dict[uuid.UUID, list] = {}
    for r in records:
        by_tenant.setdefault(r["tenant_id"], []).append(r)
    rows = [CostRow(tenant_id=t, **_cost_totals(rs).model_dump()) for t, rs in sorted(by_tenant.items())]
    return CostReport(from_date=from_date, to_date=to_date, rows=rows, totals=_cost_totals(records))


class DaySpend(BaseModel):
    day: date
    micro_usd: int


class ProviderBalance(BaseModel):
    amount: str  # as the provider wrote it
    currency: str
    read_at: datetime


class ProviderSpend(BaseModel):
    id: Literal["azure_speech", "anthropic", "deepseek", "openai"]
    total_micro_usd: int = 0  # lifetime; never goes down (both tables are append-only)
    uncharged_micro_usd: int = 0  # the part of it that no client was charged for (uncharged.py)
    first_day: date | None = None
    days: list[DaySpend] = []  # only days with spend, inside [from, to]
    balance: ProviderBalance | None = None  # null: no reading


class ProviderSpendReport(BaseModel):
    """The provider totals + unsplit_total_micro_usd = total_micro_usd, always."""

    as_of: datetime
    from_date: date = Field(serialization_alias="from")
    to_date: date = Field(serialization_alias="to")
    tz: str  # where a day starts and ends
    currency: Currency = "USD"
    total_micro_usd: int
    unsplit_total_micro_usd: int  # recorded before the split existed: the provider is unknown
    providers: list[ProviderSpend]


def balance_out(row) -> ProviderBalance | None:
    return row and ProviderBalance(amount=row.total, currency=row.currency, read_at=row.read_at)


@admin_router.get("/reports/provider-spend", response_model=ProviderSpendReport)
def provider_spend(
    from_date: Annotated[date, Query(alias="from", **DAY_RANGE)],
    to_date: Annotated[date, Query(alias="to", **DAY_RANGE)],
    tz: Annotated[str, Query(max_length=64)] = "Africa/Cairo",
    db: Session = Depends(get_session),
):
    """What we spent at each provider: the lifetime total, and each day of [from, to] in `tz` (at most 62 days)."""
    _report_days(from_date, to_date, tz)
    as_of = db.scalar(select(func.now()))

    def day(created_at):
        return cast(func.timezone(tz, created_at), Date).label("day")

    # One query for the totals and the days, so they agree while attempts are being charged.
    charged = select(
        day(UsageEntry.created_at),
        literal(False).label("uncharged"),
        UsageEntry.provider,
        UsageEntry.feedback_provider,
        func.coalesce(func.sum(UsageEntry.speech_cost_micro_usd), 0).label("speech"),
        func.coalesce(func.sum(UsageEntry.feedback_cost_micro_usd), 0).label("feedback"),
        func.sum(UsageEntry.cost_micro_usd).label("cost"),
    ).group_by("day", UsageEntry.provider, UsageEntry.feedback_provider)
    paid = func.sum(UnchargedSpend.micro_usd)
    not_charged = select(
        day(UnchargedSpend.created_at), literal(True), UnchargedSpend.provider, literal(""), paid, literal(0), paid
    ).group_by("day", UnchargedSpend.provider)
    records = db.execute(union_all(charged, not_charged)).mappings()
    spent: dict[str, dict[date, int]] = {"azure_speech": {}, "anthropic": {}, "deepseek": {}, "openai": {}}
    lost = dict.fromkeys(spent, 0)
    total = 0
    for r in records:
        total += int(r["cost"])
        if r["uncharged"] and r["provider"] in lost:
            lost[r["provider"]] += int(r["cost"])
        speech = "azure_speech" if r["provider"] == "azure" else r["provider"]
        for name, amount in ((speech, int(r["speech"])), (r["feedback_provider"], int(r["feedback"]))):
            if amount and name in spent:
                spent[name][r["day"]] = spent[name].get(r["day"], 0) + amount
    if not spent["openai"] and not runtime.read(db, get_settings()).settings.uses_openai:
        del spent["openai"]  # an older panel does not know it, so it appears only once it is used
    read = balances.latest(db)
    providers = [
        ProviderSpend(
            id=name,
            total_micro_usd=sum(days.values()),
            uncharged_micro_usd=lost[name],
            first_day=min(days, default=None),
            days=[DaySpend(day=d, micro_usd=v) for d, v in sorted(days.items()) if from_date <= d <= to_date],
            balance=balance_out(read.get(name)),
        )
        for name, days in spent.items()
    ]
    return ProviderSpendReport(
        as_of=as_of,
        from_date=from_date,
        to_date=to_date,
        tz=tz,
        total_micro_usd=total,
        unsplit_total_micro_usd=total - sum(p.total_micro_usd for p in providers),
        providers=providers,
    )


class Activity(BaseModel):
    students: int = 0  # distinct
    attempts: int = 0
    billed_ms: int = 0


class DayActivity(Activity):
    day: date


class TenantActivity(BaseModel):
    tenant_id: uuid.UUID
    slug: str
    total: Activity  # lifetime
    last_30d: Activity  # the 30 days ending with `to`
    days: list[DayActivity]  # only days with attempts, inside [from, to]


class ActivityReport(BaseModel):
    """Counts only: no student is named or identified. Distinct students of several days cannot be added up."""

    as_of: datetime
    from_date: date = Field(serialization_alias="from")
    to_date: date = Field(serialization_alias="to")
    tz: str
    tenants: list[TenantActivity]


@admin_router.get("/reports/activity", response_model=ActivityReport)
def activity_report(
    from_date: Annotated[date, Query(alias="from", **DAY_RANGE)],
    to_date: Annotated[date, Query(alias="to", **DAY_RANGE)],
    tz: Annotated[str, Query(max_length=64)] = "Africa/Cairo",
    db: Session = Depends(get_session),
):
    """How many students used Speaking at each client, per day, over 30 days and in total (charged attempts only,
    without the teachers' own recordings)."""
    zone = _report_days(from_date, to_date, tz)
    # One snapshot for the queries below, so the days and the totals agree while attempts are being charged.
    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    as_of = db.scalar(select(func.now()))
    counts = (
        func.count(UsageEntry.student_ref.distinct()).label("students"),
        func.count().label("attempts"),
        func.sum(UsageEntry.billed_ms).label("billed_ms"),
    )

    def since(day: date):
        return UsageEntry.created_at >= datetime.combine(day, time.min, zone)

    until = UsageEntry.created_at < datetime.combine(to_date + timedelta(days=1), time.min, zone)
    per_tenant = select(UsageEntry.tenant_id, *counts).where(ATTEMPT).group_by(UsageEntry.tenant_id)

    def by_tenant(q) -> dict[uuid.UUID, Activity]:
        return {r.tenant_id: Activity(**r._mapping) for r in db.execute(q)}

    total = by_tenant(per_tenant)
    last_30d = by_tenant(per_tenant.where(since(to_date - timedelta(days=29)), until))
    day = cast(func.timezone(tz, UsageEntry.created_at), Date).label("day")
    days: dict[uuid.UUID, list[DayActivity]] = {}
    in_range = select(UsageEntry.tenant_id, day, *counts).where(ATTEMPT, since(from_date), until)
    for r in db.execute(in_range.group_by(UsageEntry.tenant_id, "day").order_by("day")):
        days.setdefault(r.tenant_id, []).append(DayActivity(**r._mapping))
    return ActivityReport(
        as_of=as_of,
        from_date=from_date,
        to_date=to_date,
        tz=tz,
        tenants=[
            TenantActivity(
                tenant_id=t.id,
                slug=t.slug,
                total=total.get(t.id, Activity()),
                last_30d=last_30d.get(t.id, Activity()),
                days=days.get(t.id, []),
            )
            for t in db.scalars(select(Tenant).order_by(Tenant.slug))
        ],
    )

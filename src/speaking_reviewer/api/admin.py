import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.deps import require_admin
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ApiKey, ExtraRequest, ExtraStatus, Pack, Tenant, UsageEntry
from speaking_reviewer.security import generate_api_key, hash_api_key

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])

MS_PER_MIN = 60_000


def _tenant(db: Session, tenant_id: uuid.UUID) -> Tenant:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(404, "tenant not found")
    return tenant


@router.post("/tenants", response_model=schemas.TenantOut, status_code=201)
def create_tenant(body: schemas.TenantCreate, db: Session = Depends(get_session)):
    s = get_settings()
    tenant = Tenant(
        slug=body.slug,
        name=body.name,
        cycle_day=body.cycle_day,
        pool_ms=body.pool_minutes * MS_PER_MIN if body.pool_minutes else s.default_pool_seconds * 1000,
        default_student_ms=(
            body.default_student_minutes * MS_PER_MIN
            if body.default_student_minutes
            else s.default_student_seconds * 1000
        ),
    )
    db.add(tenant)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "slug already exists") from None
    return tenant


@router.get("/tenants", response_model=list[schemas.TenantOut])
def list_tenants(db: Session = Depends(get_session)):
    return db.scalars(select(Tenant).order_by(Tenant.created_at)).all()


@router.get("/tenants/{tenant_id}", response_model=schemas.TenantOut)
def get_tenant(tenant_id: uuid.UUID, db: Session = Depends(get_session)):
    return _tenant(db, tenant_id)


@router.patch("/tenants/{tenant_id}", response_model=schemas.TenantOut)
def update_tenant(tenant_id: uuid.UUID, body: schemas.TenantUpdate, db: Session = Depends(get_session)):
    tenant = _tenant(db, tenant_id)
    data = body.model_dump(exclude_unset=True)
    if "pool_minutes" in data and data["pool_minutes"] is not None:
        tenant.pool_ms = data.pop("pool_minutes") * MS_PER_MIN
    if "default_student_minutes" in data and data["default_student_minutes"] is not None:
        tenant.default_student_ms = data.pop("default_student_minutes") * MS_PER_MIN
    data.pop("pool_minutes", None)
    data.pop("default_student_minutes", None)
    for field, value in data.items():
        if value is not None:
            setattr(tenant, field, value)
    db.commit()
    return tenant


@router.post("/tenants/{tenant_id}/keys", response_model=schemas.KeyCreated, status_code=201)
def create_key(tenant_id: uuid.UUID, body: schemas.KeyCreate, db: Session = Depends(get_session)):
    _tenant(db, tenant_id)
    plain = generate_api_key()
    key = ApiKey(tenant_id=tenant_id, label=body.label, prefix=plain[:8], key_hash=hash_api_key(plain))
    db.add(key)
    db.commit()
    return schemas.KeyCreated(**schemas.KeyOut.model_validate(key).model_dump(), key=plain)


@router.get("/tenants/{tenant_id}/keys", response_model=list[schemas.KeyOut])
def list_keys(tenant_id: uuid.UUID, db: Session = Depends(get_session)):
    _tenant(db, tenant_id)
    return db.scalars(select(ApiKey).where(ApiKey.tenant_id == tenant_id).order_by(ApiKey.created_at)).all()


@router.delete("/tenants/{tenant_id}/keys/{key_id}", response_model=schemas.KeyOut)
def revoke_key(tenant_id: uuid.UUID, key_id: uuid.UUID, db: Session = Depends(get_session)):
    key = db.get(ApiKey, key_id)
    if key is None or key.tenant_id != tenant_id:
        raise HTTPException(404, "key not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        db.commit()
    return key


@router.get("/tenants/{tenant_id}/standing", response_model=schemas.StandingOut)
def tenant_standing(tenant_id: uuid.UUID, db: Session = Depends(get_session)):
    return _standing_out(ledger.standing(db, _tenant(db, tenant_id)))


@router.get("/tenants/{tenant_id}/usage", response_model=schemas.UsageSummary)
def tenant_usage(tenant_id: uuid.UUID, db: Session = Depends(get_session)):
    tenant = _tenant(db, tenant_id)
    start = ledger.standing(db, tenant).cycle_start
    row = db.execute(
        select(
            func.count(UsageEntry.id),
            func.coalesce(func.sum(UsageEntry.billed_ms), 0),
            func.coalesce(func.sum(UsageEntry.deepseek_tokens_cached), 0),
            func.coalesce(func.sum(UsageEntry.deepseek_tokens_uncached), 0),
            func.coalesce(func.sum(UsageEntry.deepseek_tokens_out), 0),
            func.coalesce(func.sum(UsageEntry.cost_micro_usd), 0),
            func.coalesce(func.sum(UsageEntry.storage_bytes), 0),
        ).where(UsageEntry.tenant_id == tenant_id, UsageEntry.cycle_start == start)
    ).one()
    return schemas.UsageSummary(
        cycle_start=start,
        **dict(
            zip(
                [
                    "attempts",
                    "billed_ms",
                    "deepseek_tokens_cached",
                    "deepseek_tokens_uncached",
                    "deepseek_tokens_out",
                    "cost_micro_usd",
                    "storage_bytes",
                ],
                (int(v) for v in row),
                strict=True,
            )
        ),
    )


@router.put("/tenants/{tenant_id}/packs", response_model=list[schemas.PackOut])
def set_packs(tenant_id: uuid.UUID, body: schemas.PacksPut, db: Session = Depends(get_session)):
    """Replace the tenant's pack list (an empty list restores the global defaults)."""
    _tenant(db, tenant_id)
    if len({p.minutes for p in body.packs}) != len(body.packs):
        raise HTTPException(422, "duplicate pack size")
    db.execute(delete(Pack).where(Pack.tenant_id == tenant_id))
    db.add_all(Pack(tenant_id=tenant_id, minutes=p.minutes, price_usd_cents=p.price_usd_cents) for p in body.packs)
    db.commit()
    return sorted(body.packs, key=lambda p: p.minutes)


@router.get("/extra-requests", response_model=list[schemas.ExtraRequestOut])
def list_extra_requests(status: ExtraStatus | None = None, db: Session = Depends(get_session)):
    q = select(ExtraRequest).order_by(ExtraRequest.created_at)
    if status is not None:
        q = q.where(ExtraRequest.status == status)
    return db.scalars(q).all()


def _decide(db: Session, request_id: uuid.UUID, status: ExtraStatus) -> ExtraRequest:
    req = db.scalar(select(ExtraRequest).where(ExtraRequest.id == request_id).with_for_update())
    if req is None:
        raise HTTPException(404, "request not found")
    if req.status != ExtraStatus.PENDING:
        raise HTTPException(409, f"already {req.status.value}")
    req.status = status
    req.decided_at = datetime.now(UTC)
    if status == ExtraStatus.APPROVED:
        # Valid for the tenant's current cycle only; no rollover.
        req.cycle_start = ledger.standing(db, _tenant(db, req.tenant_id)).cycle_start
    db.commit()
    return req


@router.post("/extra-requests/{request_id}/approve", response_model=schemas.ExtraRequestOut)
def approve_extra(request_id: uuid.UUID, db: Session = Depends(get_session)):
    return _decide(db, request_id, ExtraStatus.APPROVED)


@router.post("/extra-requests/{request_id}/reject", response_model=schemas.ExtraRequestOut)
def reject_extra(request_id: uuid.UUID, db: Session = Depends(get_session)):
    return _decide(db, request_id, ExtraStatus.REJECTED)


def _standing_out(st: ledger.Standing) -> schemas.StandingOut:
    return schemas.StandingOut(
        cycle_start=st.cycle_start,
        tenant_limit_ms=st.tenant_limit_ms,
        tenant_used_ms=st.tenant_used_ms,
        tenant_remaining_ms=st.tenant_remaining_ms,
        student_limit_ms=st.student_limit_ms,
        student_used_ms=st.student_used_ms,
        student_remaining_ms=st.student_remaining_ms,
    )

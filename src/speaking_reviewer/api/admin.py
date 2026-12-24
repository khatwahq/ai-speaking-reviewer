import base64
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.deps import require_admin
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ApiKey, ExtraRequest, ExtraStatus, Tenant, TenantSettingChange, UsageEntry
from speaking_reviewer.security import generate_api_key, hash_api_key

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])

MS_PER_MIN = 60_000
MAX_PAGE = 200


def _tenant(db: Session, tenant_id: uuid.UUID, *, lock: bool = False) -> Tenant:
    tenant = db.get(Tenant, tenant_id, with_for_update=lock)
    if tenant is None:
        raise HTTPException(404, "tenant not found")
    return tenant


def _set_prosody(db: Session, tenant: Tenant, enabled: bool, changed_by: str | None) -> None:
    """Change the paid add-on and keep who did it; writing the same value again records nothing."""
    if tenant.prosody_enabled == enabled:
        return
    change = {"old_value": str(tenant.prosody_enabled).lower(), "new_value": str(enabled).lower()}
    tenant.prosody_enabled = enabled
    db.add(TenantSettingChange(tenant_id=tenant.id, setting="prosody_enabled", changed_by=changed_by, **change))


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
        db.flush()
        _set_prosody(db, tenant, body.prosody_enabled, body.changed_by)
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
    tenant = _tenant(db, tenant_id, lock=True)
    data = body.model_dump(exclude_unset=True, exclude={"changed_by", "prosody_enabled"})
    if body.prosody_enabled is not None:
        _set_prosody(db, tenant, body.prosody_enabled, body.changed_by)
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
def create_key(
    tenant_id: uuid.UUID,
    body: schemas.KeyCreate,
    idempotency_key: schemas.IdempotencyKey = None,
    db: Session = Depends(get_session),
):
    _tenant(db, tenant_id, lock=idempotency_key is not None)
    if idempotency_key is not None:
        existing = db.scalar(
            select(ApiKey).where(ApiKey.tenant_id == tenant_id, ApiKey.idempotency_key == idempotency_key)
        )
        if existing is not None:
            if existing.label != body.label:
                raise HTTPException(409, "idempotency key reused with a different request")
            # A repeat: the metadata only, never the value (only its hash is stored).
            out = schemas.KeyOut.model_validate(existing)
            return JSONResponse(out.model_dump(mode="json"), status_code=200)
    plain = generate_api_key()
    key = ApiKey(
        tenant_id=tenant_id,
        label=body.label,
        prefix=plain[:8],
        key_hash=hash_api_key(plain),
        idempotency_key=idempotency_key,
    )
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
            func.coalesce(func.sum(UsageEntry.feedback_tokens_in), 0),
            func.coalesce(func.sum(UsageEntry.feedback_tokens_cached), 0),
            func.coalesce(func.sum(UsageEntry.feedback_tokens_out), 0),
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
                    "feedback_tokens_in",
                    "feedback_tokens_cached",
                    "feedback_tokens_out",
                    "cost_micro_usd",
                    "storage_bytes",
                ],
                (int(v) for v in row),
                strict=True,
            )
        ),
    )


def _cursor(req: ExtraRequest) -> str:
    return base64.urlsafe_b64encode(f"{req.created_at.isoformat()}|{req.id}".encode()).decode()


def _parse_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created_at, request_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return datetime.fromisoformat(created_at), uuid.UUID(request_id)
    except ValueError:
        raise HTTPException(422, "invalid cursor") from None


@router.get("/extra-requests", response_model=list[schemas.AdminExtraRequestOut])
def list_extra_requests(
    response: Response,
    status: ExtraStatus | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: Annotated[int | None, Query(ge=1, le=MAX_PAGE)] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    db: Session = Depends(get_session),
):
    """Oldest first. Without `limit` or `cursor`, everything; else one page, with `X-Next-Cursor` if more follow."""
    q = select(ExtraRequest).order_by(ExtraRequest.created_at, ExtraRequest.id)
    if status is not None:
        q = q.where(ExtraRequest.status == status)
    if tenant_id is not None:
        q = q.where(ExtraRequest.tenant_id == tenant_id)
    if cursor is not None:
        q = q.where(tuple_(ExtraRequest.created_at, ExtraRequest.id) > _parse_cursor(cursor))
        limit = limit or MAX_PAGE
    if limit is None:
        return db.scalars(q).all()
    rows = db.scalars(q.limit(limit + 1)).all()
    if len(rows) > limit:
        rows = rows[:limit]
        response.headers["X-Next-Cursor"] = _cursor(rows[-1])
    return rows


@router.get("/extra-requests/{request_id}", response_model=schemas.AdminExtraRequestOut)
def get_extra_request(request_id: uuid.UUID, db: Session = Depends(get_session)):
    req = db.get(ExtraRequest, request_id)
    if req is None:
        raise HTTPException(404, "request not found")
    return req


def _decide(db: Session, request_id: uuid.UUID, status: ExtraStatus, body: schemas.DecisionIn | None) -> ExtraRequest:
    body = body or schemas.DecisionIn()
    req = db.scalar(select(ExtraRequest).where(ExtraRequest.id == request_id).with_for_update())
    if req is None:
        raise HTTPException(404, "request not found")
    if req.status == status:  # a repeat of the same decision: the record stays as first decided
        return req
    if req.status != ExtraStatus.PENDING:
        raise HTTPException(409, f"already {req.status.value}")
    if status == ExtraStatus.APPROVED:
        # Valid for the tenant's current cycle only; no rollover.
        start = ledger.standing(db, _tenant(db, req.tenant_id)).cycle_start
        if body.expected_cycle_start not in (None, start):
            raise HTTPException(409, f"cycle moved: current cycle starts {start.isoformat()}")
        req.cycle_start = start
    req.status = status
    req.decided_at = datetime.now(UTC)
    req.decided_by = body.decided_by
    db.commit()
    db.refresh(req)  # as stored, so a repeat of this decision answers with the identical record
    return req


@router.post("/extra-requests/{request_id}/approve", response_model=schemas.AdminExtraRequestOut)
def approve_extra(request_id: uuid.UUID, body: schemas.DecisionIn | None = None, db: Session = Depends(get_session)):
    return _decide(db, request_id, ExtraStatus.APPROVED, body)


@router.post("/extra-requests/{request_id}/reject", response_model=schemas.AdminExtraRequestOut)
def reject_extra(request_id: uuid.UUID, body: schemas.DecisionIn | None = None, db: Session = Depends(get_session)):
    return _decide(db, request_id, ExtraStatus.REJECTED, body)


def _standing_out(st: ledger.Standing) -> schemas.StandingOut:
    return schemas.StandingOut(
        cycle_start=st.cycle_start,
        tenant_limit_ms=st.tenant_limit_ms,
        tenant_used_ms=st.tenant_used_ms,
        tenant_remaining_ms=st.tenant_remaining_ms,
        student_limit_ms=st.student_limit_ms,
        student_used_ms=st.student_used_ms,
        student_remaining_ms=st.student_remaining_ms,
        student_extra_ms=st.student_extra_ms,
    )

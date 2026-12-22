from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.admin import MS_PER_MIN, _standing_out
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ExtraRequest, Pack, StudentLimit, Tenant

router = APIRouter(prefix="/v1", tags=["tenant"])

StudentRef = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]


@router.get("/quota", response_model=schemas.StandingOut)
def quota(tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    return _standing_out(ledger.standing(db, tenant))


@router.get("/students/{student_ref}/quota", response_model=schemas.StandingOut)
def student_quota(
    student_ref: StudentRef, tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)
):
    return _standing_out(ledger.standing(db, tenant, student_ref))


@router.put("/students/{student_ref}/limit", response_model=schemas.StandingOut)
def set_student_limit(
    student_ref: StudentRef,
    body: schemas.StudentLimitIn,
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    row = db.scalar(
        select(StudentLimit).where(StudentLimit.tenant_id == tenant.id, StudentLimit.student_ref == student_ref)
    )
    if row is None:
        db.add(StudentLimit(tenant_id=tenant.id, student_ref=student_ref, limit_ms=body.minutes * MS_PER_MIN))
    else:
        row.limit_ms = body.minutes * MS_PER_MIN
    db.commit()
    return _standing_out(ledger.standing(db, tenant, student_ref))


@router.post("/extra-requests", response_model=schemas.ExtraRequestOut, status_code=201)
def request_extra(
    body: schemas.ExtraRequestIn, tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)
):
    req = ExtraRequest(tenant_id=tenant.id, ms=body.minutes * MS_PER_MIN, note=body.note)
    db.add(req)
    db.commit()
    return req


@router.get("/extra-requests", response_model=list[schemas.ExtraRequestOut])
def my_extra_requests(tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    return db.scalars(
        select(ExtraRequest).where(ExtraRequest.tenant_id == tenant.id).order_by(ExtraRequest.created_at)
    ).all()


@router.put("/default-allowance", response_model=schemas.TenantOutLite)
def set_default_allowance(
    body: schemas.DefaultAllowanceIn, tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)
):
    """The teacher sets the per-student allowance in the LMS; students without an override follow it."""
    tenant.default_student_ms = body.minutes * MS_PER_MIN
    db.commit()
    return schemas.TenantOutLite(default_student_ms=tenant.default_student_ms, pool_ms=tenant.pool_ms)


@router.post("/students/{student_ref}/extra", response_model=schemas.StandingOut)
def give_student_extra(
    student_ref: StudentRef,
    body: schemas.StudentExtraIn,
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    """Add minutes on top of the student's current limit (their override, or the default allowance)."""
    db.refresh(tenant, with_for_update=True)  # two concurrent grants must both land
    row = db.scalar(
        select(StudentLimit).where(StudentLimit.tenant_id == tenant.id, StudentLimit.student_ref == student_ref)
    )
    if row is None:
        db.add(
            StudentLimit(
                tenant_id=tenant.id,
                student_ref=student_ref,
                limit_ms=tenant.default_student_ms + body.minutes * MS_PER_MIN,
            )
        )
    else:
        row.limit_ms += body.minutes * MS_PER_MIN
    db.commit()
    return _standing_out(ledger.standing(db, tenant, student_ref))


@router.post("/students/quota", response_model=schemas.BulkQuotaOut)
def bulk_quota(body: schemas.BulkQuotaIn, tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    """Quota of many students at once (class list). Unknown students report the default allowance and 0 used."""
    base, rows = ledger.standings_bulk(db, tenant, body.student_refs)
    return schemas.BulkQuotaOut(
        cycle_start=base.cycle_start,
        tenant_limit_ms=base.tenant_limit_ms,
        tenant_used_ms=base.tenant_used_ms,
        tenant_remaining_ms=base.tenant_remaining_ms,
        students=[schemas.StudentStandingOut(student_ref=ref, **_standing_out(st).model_dump()) for ref, st in rows],
    )


@router.get("/packs", response_model=list[schemas.PackOut])
def packs(tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    """Extra-minute packs this tenant can request, with prices set by the Control Plane (global defaults if none)."""
    rows = db.scalars(select(Pack).where(Pack.tenant_id == tenant.id).order_by(Pack.minutes)).all()
    if rows:
        return [schemas.PackOut(minutes=p.minutes, price_usd_cents=p.price_usd_cents) for p in rows]
    return [schemas.PackOut(minutes=m, price_usd_cents=c) for m, c in get_settings().default_packs]

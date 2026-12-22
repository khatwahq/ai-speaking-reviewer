from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.admin import MS_PER_MIN, _standing_out
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ExtraRequest, StudentLimit, Tenant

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

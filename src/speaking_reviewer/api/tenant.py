from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.admin import MS_PER_MIN, _standing_out
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.db import get_session
from speaking_reviewer.locales import DEFAULT_LOCALE, LOCALES
from speaking_reviewer.models import ExtraRequest, StudentLimit, Tenant, TenantPacks

router = APIRouter(prefix="/v1", tags=["tenant"])

StudentRef = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]


@router.get("/locales", response_model=schemas.LocalesOut)
def list_locales(tenant: Tenant = Depends(current_tenant)):
    """The locales a question can be assessed in: send one as `locale` on POST /v1/assessments."""
    return schemas.LocalesOut(
        default=DEFAULT_LOCALE,
        locales=[
            schemas.LocaleOut(locale=loc.code, language=loc.language, label=loc.label) for loc in LOCALES.values()
        ],
    )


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


def _is_same_request(req: ExtraRequest, body: schemas.ExtraRequestIn) -> bool:
    return req.note == body.note and req.pack_id == body.pack_id and body.minutes in (None, req.ms // MS_PER_MIN)


@router.post(
    "/extra-requests",
    response_model=schemas.ExtraRequestOut,
    status_code=201,
    responses={
        409: {"description": "The Idempotency-Key was already used with a different request"},
    },
)
def request_extra(
    body: schemas.ExtraRequestIn,
    idempotency_key: schemas.IdempotencyKey = None,
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    if idempotency_key is not None:
        # The tenant row lock makes a concurrent double click wait and then find the first request.
        db.execute(select(Tenant.id).where(Tenant.id == tenant.id).with_for_update())
        existing = db.scalar(
            select(ExtraRequest).where(
                ExtraRequest.tenant_id == tenant.id, ExtraRequest.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            if not _is_same_request(existing, body):
                raise HTTPException(409, "idempotency key reused with a different request")
            return existing
    minutes, price_minor, currency = body.minutes, None, None
    if body.pack_id is not None:
        offer = db.get(TenantPacks, tenant.id)
        pack = next((p for p in offer.packs if p["id"] == body.pack_id), None) if offer else None
        if pack is None:
            raise HTTPException(422, "unknown pack_id")
        if minutes not in (None, pack["minutes"]):
            raise HTTPException(422, "minutes does not match the pack")
        minutes, price_minor, currency = pack["minutes"], pack["price_minor"], offer.currency
    req = ExtraRequest(
        tenant_id=tenant.id,
        ms=minutes * MS_PER_MIN,
        note=body.note,
        idempotency_key=idempotency_key,
        pack_id=body.pack_id,
        price_minor=price_minor,
        currency=currency,
    )
    db.add(req)
    db.commit()
    return req


@router.get("/extra-requests", response_model=list[schemas.ExtraRequestOut])
def my_extra_requests(tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)):
    return db.scalars(
        select(ExtraRequest).where(ExtraRequest.tenant_id == tenant.id).order_by(ExtraRequest.created_at)
    ).all()

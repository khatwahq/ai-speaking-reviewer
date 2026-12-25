"""Student allowances set by the teacher (through the LMS), and the bulk quota read.

Nothing here writes the tenant pool. The pool is `pool_ms` (admin only) plus extra-minute requests approved by the
Control Plane; a student allowance is only a second, lower-level limit inside it.
"""

import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from speaking_reviewer import ledger
from speaking_reviewer.api import schemas
from speaking_reviewer.api.admin import MS_PER_MIN, _standing_out, change_setting
from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.api.tenant import StudentRef
from speaking_reviewer.db import get_session
from speaking_reviewer.models import StudentExtra, Tenant

router = APIRouter(prefix="/v1", tags=["tenant"])

MAX_BULK_STUDENTS = 200
_REF = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def _default_out(tenant: Tenant) -> schemas.DefaultStudentLimitOut:
    return schemas.DefaultStudentLimitOut(
        minutes=tenant.default_student_ms // MS_PER_MIN, default_student_ms=tenant.default_student_ms
    )


@router.get("/default-student-limit", response_model=schemas.DefaultStudentLimitOut)
def get_default_student_limit(tenant: Tenant = Depends(current_tenant)):
    return _default_out(tenant)


@router.put("/default-student-limit", response_model=schemas.DefaultStudentLimitOut)
def set_default_student_limit(
    body: schemas.StudentLimitIn, tenant: Tenant = Depends(current_tenant), db: Session = Depends(get_session)
):
    db.refresh(tenant, with_for_update=True)
    # The LMS says no name here: the history shows that the client changed it, not Khatwa.
    change_setting(db, tenant, "default_student_ms", body.minutes * MS_PER_MIN, "tenant-api")
    db.commit()
    return _default_out(tenant)


@router.put("/students/{student_ref}/extra-minutes", response_model=schemas.StandingOut)
def set_student_extra(
    student_ref: StudentRef,
    body: schemas.StudentExtraIn,
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    """Set (not add to) the student's extra minutes for the current cycle, so a repeated call changes nothing."""
    extra_ms = body.minutes * MS_PER_MIN
    db.execute(
        insert(StudentExtra)
        .values(
            tenant_id=tenant.id,
            student_ref=student_ref,
            cycle_start=ledger.standing(db, tenant).cycle_start,
            extra_ms=extra_ms,
        )
        .on_conflict_do_update(index_elements=["tenant_id", "student_ref", "cycle_start"], set_={"extra_ms": extra_ms})
    )
    db.commit()
    return _standing_out(ledger.standing(db, tenant, student_ref))


@router.get("/students/quota", response_model=schemas.StudentsStandingOut)
def students_quota(
    refs: Annotated[str, Query(description=f"Comma-separated student refs, 1 to {MAX_BULK_STUDENTS}")],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    wanted = refs.split(",")
    if len(wanted) > MAX_BULK_STUDENTS:
        raise HTTPException(422, f"at most {MAX_BULK_STUDENTS} students per call")
    if not all(_REF.fullmatch(ref) for ref in wanted):
        raise HTTPException(422, "invalid student ref")
    wanted = list(dict.fromkeys(wanted))
    whole, students = ledger.student_standings(db, tenant, wanted)
    return schemas.StudentsStandingOut(
        cycle_start=whole.cycle_start,
        tenant_limit_ms=whole.tenant_limit_ms,
        tenant_used_ms=whole.tenant_used_ms,
        tenant_remaining_ms=whole.tenant_remaining_ms,
        results=[
            schemas.StudentStandingOut(
                student_ref=ref,
                student_limit_ms=st.student_limit_ms,
                student_used_ms=st.student_used_ms,
                student_remaining_ms=st.student_remaining_ms,
                student_extra_ms=st.student_extra_ms,
            )
            for ref, st in students.items()
        ],
    )

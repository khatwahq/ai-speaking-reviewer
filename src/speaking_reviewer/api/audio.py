"""The teacher listens to a recording (through the LMS): streamed to the tenant that owns it, every request logged."""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from speaking_reviewer.api.deps import current_tenant
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Assessment, Tenant
from speaking_reviewer.storage import get_storage

router = APIRouter(prefix="/v1", tags=["assessments"])

# The access log for recordings. Uvicorn configures no handler for application loggers, so give it one.
audit = logging.getLogger("speaking_reviewer.audit")
audit.setLevel(logging.INFO)
if not audit.handlers:
    audit.addHandler(logging.StreamHandler())


@router.get(
    "/assessments/{assessment_id}/audio",
    response_class=FileResponse,
    responses={200: {"content": {"audio/wav": {}}, "description": "The recording as it was uploaded"}},
)
def get_audio(
    assessment_id: Annotated[uuid.UUID, Path()],
    tenant: Tenant = Depends(current_tenant),
    db: Session = Depends(get_session),
):
    job = db.get(Assessment, assessment_id)
    path = None
    if job is not None and job.tenant_id == tenant.id:
        storage = get_storage()
        try:
            candidate = storage.path(job.audio_path)
        except ValueError:
            candidate = None
        # Even a wrong stored path must not reach outside this tenant's own directory.
        if candidate is not None and candidate.is_relative_to(storage.root / str(tenant.id)) and candidate.is_file():
            path = candidate
    audit.info(
        "recording access tenant=%s assessment=%s outcome=%s",
        tenant.id,
        assessment_id,
        "served" if path else "not_found",
    )
    if path is None:  # another tenant's assessment looks exactly like a missing one
        raise HTTPException(404, "recording not found")
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{assessment_id}.wav",
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )

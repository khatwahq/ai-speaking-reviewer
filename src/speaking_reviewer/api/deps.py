from datetime import UTC, datetime, timedelta

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import ApiKey, Tenant, TenantStatus
from speaking_reviewer.security import constant_time_equal, hash_api_key

LAST_USED_GRANULARITY = timedelta(minutes=1)


def require_admin(x_admin_key: str = Header(default="")) -> None:
    configured = get_settings().admin_key
    if not configured or not x_admin_key or not constant_time_equal(x_admin_key, configured):
        raise HTTPException(401, "invalid admin key")


def current_tenant(x_api_key: str = Header(default=""), db: Session = Depends(get_session)) -> Tenant:
    if not x_api_key:
        raise HTTPException(401, "missing api key")
    key = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(x_api_key), ApiKey.revoked_at.is_(None)))
    if key is None:
        raise HTTPException(401, "invalid api key")
    tenant = db.get(Tenant, key.tenant_id)
    if tenant is None or tenant.status != TenantStatus.ACTIVE:
        raise HTTPException(403, "tenant suspended")
    now = datetime.now(UTC)
    if key.last_used_at is None or now - key.last_used_at > LAST_USED_GRANULARITY:  # at most one write a minute
        key.last_used_at = now
        db.commit()
    return tenant

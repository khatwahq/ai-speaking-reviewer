from datetime import UTC, datetime

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from khatwa_ai.config import get_settings
from khatwa_ai.db import get_session
from khatwa_ai.models import ApiKey, Tenant, TenantStatus
from khatwa_ai.security import constant_time_equal, hash_api_key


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
    key.last_used_at = datetime.now(UTC)
    db.commit()
    return tenant

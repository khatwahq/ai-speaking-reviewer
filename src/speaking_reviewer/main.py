from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from speaking_reviewer.api import admin, assessments, audio, billing, provider_admin, quotas, settings_admin, tenant
from speaking_reviewer.body_limit import BodyLimitMiddleware
from speaking_reviewer.config import get_settings


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    get_settings().require_secrets()  # the process refuses to start without its admin key and key pepper
    yield


app = FastAPI(title="AI Speaking Reviewer", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(BodyLimitMiddleware)
app.include_router(admin.router)
app.include_router(billing.admin_router)
app.include_router(provider_admin.router)
app.include_router(settings_admin.router)
app.include_router(billing.tenant_router)
app.include_router(tenant.router)
app.include_router(assessments.router)
app.include_router(audio.router)
app.include_router(quotas.router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}

from fastapi import FastAPI

from speaking_reviewer.api import admin, assessments, audio, billing, quotas, tenant
from speaking_reviewer.body_limit import BodyLimitMiddleware

app = FastAPI(title="AI Speaking Reviewer", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(BodyLimitMiddleware)
app.include_router(admin.router)
app.include_router(billing.admin_router)
app.include_router(billing.tenant_router)
app.include_router(tenant.router)
app.include_router(assessments.router)
app.include_router(audio.router)
app.include_router(quotas.router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}

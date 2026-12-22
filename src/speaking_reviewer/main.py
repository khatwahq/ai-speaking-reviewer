from fastapi import FastAPI

from speaking_reviewer.api import admin, assessments, tenant

app = FastAPI(title="AI Speaking Reviewer", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(admin.router)
app.include_router(tenant.router)
app.include_router(assessments.router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}

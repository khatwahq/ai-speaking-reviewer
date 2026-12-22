from fastapi import FastAPI

from khatwa_ai.api import admin, tenant

app = FastAPI(title="Khatwa AI", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(admin.router)
app.include_router(tenant.router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}

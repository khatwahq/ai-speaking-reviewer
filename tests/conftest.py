import os

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

TEST_DB = os.environ.get(
    "AISR_TEST_DATABASE_URL",
    "postgresql+psycopg://speaking_reviewer:speaking_reviewer@localhost:5432/speaking_reviewer_test",
)
os.environ["AISR_DATABASE_URL"] = TEST_DB
os.environ["AISR_ADMIN_KEY"] = "test-admin-key"
os.environ["AISR_KEY_PEPPER"] = "test-pepper"

from speaking_reviewer import runtime  # noqa: E402
from speaking_reviewer.config import get_settings  # noqa: E402
from speaking_reviewer.db import get_session, reset_engine  # noqa: E402
from speaking_reviewer.main import app  # noqa: E402

ADMIN = {"X-Admin-Key": "test-admin-key"}
APPEND_ONLY = (
    "usage_ledger",
    "tenant_setting_changes",
    "provider_balances",
    "uncharged_spend",
    "azure_free_usage",
    "provider_cost_reports",
    "setting_versions",
)


@pytest.fixture(scope="session", autouse=True)
def _schema():
    get_settings.cache_clear()
    engine = create_engine(TEST_DB)
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    command.upgrade(Config("alembic.ini"), "head")  # the migration itself is under test
    yield
    reset_engine()


@pytest.fixture(autouse=True)
def _clean():
    yield
    runtime.forget()
    engine = create_engine(TEST_DB)
    with engine.begin() as c:
        # The ledger and the history refuse TRUNCATE; only this cleanup switches that off, inside its own transaction.
        for table in APPEND_ONLY:
            c.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER append_only"))
        c.execute(
            text(
                "TRUNCATE setting_versions, provider_readings, provider_cost_reports, azure_free_usage, "
                "uncharged_spend, provider_balances, provider_health, assessments, "
                "pronunciation_references, "
                "usage_ledger, extra_requests, student_limits, api_keys, tenants RESTART IDENTITY CASCADE"
            )
        )
        for table in APPEND_ONLY:
            c.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER append_only"))
    engine.dispose()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def db():
    gen = get_session()
    session = next(gen)
    yield session
    gen.close()


@pytest.fixture
def tenant(client):
    r = client.post(
        "/admin/tenants",
        json={"slug": "acme", "name": "Acme", "pool_minutes": 100, "default_student_minutes": 20},
        headers=ADMIN,
    )
    assert r.status_code == 201
    key = client.post(f"/admin/tenants/{r.json()['id']}/keys", json={"label": "lms"}, headers=ADMIN).json()
    return {"id": r.json()["id"], "key": key["key"], "headers": {"X-API-Key": key["key"]}}


@pytest.fixture(autouse=True)
def _audio_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AISR_AUDIO_DIR", str(tmp_path / "audio"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

"""Settings changed by the panel while the service runs (docs/RUNTIME_SETTINGS.md)."""

import logging

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from speaking_reviewer import jobs, runtime
from speaking_reviewer.config import get_settings
from speaking_reviewer.feedback import FeedbackResult, service
from speaking_reviewer.models import SettingVersion
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.feedback.replies import reply
from tests.test_pipeline import FakeProvider, submit

CHAIN = "feedback.chain"


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("AISR_ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("AISR_DEEPSEEK_API_KEY", "fake")
    monkeypatch.setenv("AISR_FEEDBACK_PROVIDERS", "anthropic,deepseek,template")
    get_settings.cache_clear()


def get(client):
    r = client.get("/admin/settings", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def patch(client, version, value, name=CHAIN, by="user-7"):
    body = {"version": version, "changed_by": by, "changes": {name: value}}
    return client.patch("/admin/settings", json=body, headers=ADMIN)


def store(db, version, value):
    """As a newer version of the service, or a hand, would write it."""
    db.add(SettingVersion(version=version, changed_by="x", changes=[], overrides={CHAIN: value}))
    db.commit()


def test_only_the_admin_key_opens_it(client, tenant):
    assert client.get("/admin/settings").status_code == 401
    assert client.get("/admin/settings/history", headers=tenant["headers"]).status_code == 401
    assert client.patch("/admin/settings", json={}).status_code == 401


def test_before_any_change_the_env_counts(client):
    body = get(client)
    settings = body.pop("settings")
    assert body == {"version": 0, "changed_at": None, "changed_by": None}
    assert {s["source"] for s in settings.values()} == {"env"} and list(settings) == list(runtime.SPECS)
    same = {"source": "env", "problem": None}
    assert settings[CHAIN] == same | {
        "value": ["anthropic", "deepseek"],
        "default": ["anthropic", "deepseek"],
        "owner_only": False,
        "type": "list",
        "unit": None,
        "min": 0,
        "max": 3,
        "choices": ["anthropic", "deepseek", "openai"],
    }
    assert settings["feedback.anthropic.price_input"] == same | {
        "value": 100_000,
        "default": 100_000,
        "owner_only": True,
        "type": "integer",
        "unit": "micro_usd_per_million_tokens",
        "min": 1,
        "max": 100_000_000,
        "choices": None,
    }
    model = settings["feedback.deepseek.model"]
    assert (model["value"], model["type"], model["owner_only"], model["max"]) == ("deepseek-flash", "text", True, 100)


def test_a_change_its_history_and_the_way_back(client):
    r = patch(client, 0, ["deepseek"])
    assert r.status_code == 200 and r.json() == get(client)
    assert (r.json()["version"], r.json()["changed_by"]) == (1, "user-7")
    chain = r.json()["settings"][CHAIN]
    assert (chain["value"], chain["default"], chain["source"]) == (["deepseek"], ["anthropic", "deepseek"], "panel")
    assert patch(client, 1, []).json()["settings"][CHAIN]["value"] == []  # only our template
    back = patch(client, 2, None, by="user-8").json()
    assert (back["version"], back["settings"][CHAIN]["source"]) == (3, "env")

    rows = client.get("/admin/settings/history", headers=ADMIN).json()["changes"]
    assert [(r["version"], r["changed_by"]) for r in rows] == [(3, "user-8"), (2, "user-7"), (1, "user-7")]
    assert [(c["before"], c["after"]) for r in rows for c in r["changes"]] == [
        ([], None),
        (["deepseek"], []),
        (None, ["deepseek"]),
    ]
    page = client.get("/admin/settings/history?before=3&limit=1", headers=ADMIN).json()["changes"]
    assert [r["version"] for r in page] == [2]


def test_the_same_value_again_makes_no_version(client):
    patch(client, 0, ["deepseek"])
    assert patch(client, 1, ["deepseek"]).json()["version"] == 1
    assert patch(client, 1, None).json()["version"] == 2
    assert patch(client, 2, None).json()["version"] == 2


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("anthropic", "wrong_type"),
        ([1], "wrong_type"),
        (["gemini"], "not_a_choice"),
        (["template"], "not_a_choice"),  # always last, never in the list
        (["deepseek", "deepseek"], "repeated"),
    ],
)
def test_a_wrong_value_is_refused_by_name(client, value, code):
    r = patch(client, 0, value)
    assert (r.status_code, r.json()) == (422, {"errors": {CHAIN: code}})
    assert get(client)["version"] == 0


def test_one_wrong_name_saves_nothing(client):
    body = {"version": 0, "changed_by": "u", "changes": {CHAIN: ["deepseek"], "azure.key": "x"}}
    r = client.patch("/admin/settings", json=body, headers=ADMIN)
    assert (r.status_code, r.json()) == (422, {"errors": {"azure.key": "unknown_setting"}})
    assert get(client)["version"] == 0


@pytest.mark.parametrize("body", [{"version": True}, {"version": -1}, {"changed_by": ""}, {"changes": {}}])
def test_the_request_itself_must_be_complete(client, body):
    whole = {"version": 0, "changed_by": "u", "changes": {CHAIN: []}} | body
    assert client.patch("/admin/settings", json=whole, headers=ADMIN).status_code == 422
    assert get(client)["version"] == 0


def test_text_that_cannot_be_stored_is_a_422(client):
    headers = ADMIN | {"Content-Type": "application/json"}
    for by, name in (("a\\u0000b", CHAIN), ("a\\ud800", CHAIN), ("u", "a\\ud800"), ("u", "a\\u0000")):
        raw = f'{{"version": 0, "changed_by": "{by}", "changes": {{"{name}": []}}}}'
        assert client.patch("/admin/settings", content=raw, headers=headers).status_code == 422, raw
    assert client.get("/admin/settings/history?before=2147483648", headers=ADMIN).status_code == 422
    assert get(client)["version"] == 0


def test_a_provider_without_a_key_is_refused(client, monkeypatch):
    monkeypatch.setenv("AISR_DEEPSEEK_API_KEY", "")
    get_settings.cache_clear()
    r = patch(client, 0, ["anthropic", "deepseek"])
    assert (r.status_code, r.json()) == (409, {"code": "provider_not_configured", "settings": [CHAIN]})
    assert patch(client, 0, ["anthropic"]).status_code == 200


def test_the_second_of_two_people_is_told(client, db, monkeypatch):
    assert patch(client, 0, ["deepseek"]).status_code == 200
    late = patch(client, 0, ["anthropic"])
    assert (late.status_code, late.json()) == (409, {"code": "stale_version", "settings": []})

    # both read version 1 before either saved: the primary key lets one of them through
    first_read = runtime.read(db)
    assert patch(client, 1, []).status_code == 200
    monkeypatch.setattr(runtime, "read", lambda *a: first_read)
    with pytest.raises(runtime.Refused, match="stale_version"):
        runtime.change(db, 1, {CHAIN: ["anthropic"]}, "user-9")
    monkeypatch.undo()
    db.rollback()
    assert runtime.read(db).values[CHAIN] == []


def test_a_setting_this_version_does_not_know_is_kept(client, db):
    db.add(SettingVersion(version=1, changed_by="x", changes=[], overrides={"later.setting": 5}))
    db.commit()
    assert "later.setting" not in get(client)["settings"]
    patch(client, 1, ["deepseek"])
    assert db.get(SettingVersion, 2).overrides == {"later.setting": 5, CHAIN: ["deepseek"]}


def test_an_unusable_stored_value_keeps_the_last_good_one_and_alerts_once(client, db, caplog):
    store(db, 1, ["deepseek"])
    assert runtime.read(db).values[CHAIN] == ["deepseek"]
    store(db, 2, ["later-provider"])
    with caplog.at_level(logging.CRITICAL):
        chain = get(client)["settings"][CHAIN]
        get(client)
    assert (chain["value"], chain["source"], chain["problem"]) == (["deepseek"], "panel", "not_a_choice")
    assert [r.getMessage() for r in caplog.records] == [
        "OPS_ALERT setting feedback.chain in version 2 cannot be used: not_a_choice"
    ]
    runtime.forget()  # a new process has no last good value
    chain = get(client)["settings"][CHAIN]
    assert (chain["value"], chain["source"], chain["problem"]) == (["anthropic", "deepseek"], "env", "not_a_choice")


def test_the_history_cannot_be_rewritten(client, db):
    patch(client, 0, ["deepseek"])
    for sql in (
        "UPDATE setting_versions SET changed_by='y'",
        "DELETE FROM setting_versions",
        "TRUNCATE setting_versions",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(sql))
        db.rollback()


def test_the_worker_goes_on_with_its_last_settings_while_the_database_is_away(client, monkeypatch):
    def away(*a, **kw):
        raise OperationalError("x", {}, Exception("gone"))

    patch(client, 0, ["deepseek"])
    with monkeypatch.context() as m:
        m.setattr(Session, "scalar", away)
        with pytest.raises(OperationalError):  # nothing read yet: never silently the defaults
            runtime.current()
    assert runtime.current().feedback_providers == "deepseek,template"
    with monkeypatch.context() as m:
        m.setattr(Session, "scalar", away)
        assert runtime.current().feedback_providers == "deepseek,template"


def test_the_panel_sees_the_new_roles_at_once(client):
    def roles():
        rows = client.get("/admin/providers", headers=ADMIN).json()["providers"]
        return {p["id"]: p["role"] for p in rows if p["id"] != "azure_speech"}

    assert roles() == {"anthropic": "primary", "deepseek": "fallback"}
    patch(client, 0, ["deepseek"])
    assert roles() == {"anthropic": "off", "deepseek": "primary"}
    patch(client, 1, [])
    assert roles() == {"anthropic": "off", "deepseek": "off"}


def test_openai_is_shown_while_it_is_in_the_order_in_use(client, monkeypatch):
    def shown():
        day = "?from=2026-12-01&to=2026-12-02"
        routes = ("/admin/providers", "/admin/providers/balances", f"/admin/reports/provider-spend{day}")
        found = {"openai" in [p["id"] for p in client.get(r, headers=ADMIN).json()["providers"]] for r in routes}
        assert len(found) == 1  # the three agree
        return found.pop()

    def env(**kw):
        for name, value in kw.items():
            monkeypatch.setenv(f"AISR_{name}", value)
        get_settings.cache_clear()

    assert not shown() and "feedback.openai.model" in get(client)["settings"]
    assert patch(client, 0, ["openai"]).json()["code"] == "provider_not_configured"
    env(OPENAI_API_KEY="fake")
    assert shown()
    three = ["openai", "anthropic", "deepseek"]
    assert patch(client, 0, three).json()["settings"][CHAIN]["value"] == three
    env(OPENAI_API_KEY="")
    assert shown()  # only the panel's order names it
    env(FEEDBACK_PROVIDERS="openai,template")
    patch(client, 1, ["anthropic"])
    assert not shown()  # only .env names it, and the panel's order wins
    env(FEEDBACK_PROVIDERS="template,openai")
    patch(client, 2, None)
    assert not shown()  # after the template: never called


def test_the_next_recording_uses_the_new_order_and_the_running_one_keeps_its_own(client, tenant, db, monkeypatch):
    def fake(name):
        class Client:
            def generate(self, data):
                return FeedbackResult(reply(), name, 0, 1, 1, 1, name)

        made = Client()
        made.name = name
        return lambda settings: made

    monkeypatch.setattr(service, "BUILDERS", {n: fake(n) for n in ("anthropic", "deepseek")})

    class ChangesMeanwhile(FakeProvider):
        def assess(self, *a, **kw):
            assert patch(client, 0, ["deepseek"]).status_code == 200
            return super().assess(*a, **kw)

    def mark(provider, attempt):
        submit(client, tenant, attempt=attempt)
        assert jobs.run_once(db, AssessmentPipeline(provider, get_storage(), settings=runtime.current))
        sql = "SELECT feedback_provider FROM usage_ledger WHERE idempotency_key = :a"
        return db.execute(text(sql), {"a": attempt}).scalar_one()

    assert mark(ChangesMeanwhile(), "a-1") == "anthropic"
    assert mark(FakeProvider(), "a-2") == "deepseek"
    patch(client, 1, [])
    assert mark(FakeProvider(), "a-3") == "template"

"""Models and prices from the panel: one real call proves a new model, and every ledger row names what it used."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from speaking_reviewer import jobs, runtime
from speaking_reviewer.api import provider_admin
from speaking_reviewer.config import get_settings
from speaking_reviewer.feedback import FeedbackResult, service
from speaking_reviewer.feedback.deepseek import SYSTEM_PROMPT, DeepSeekFeedbackClient, FeedbackError
from speaking_reviewer.models import UnchargedSpend, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.feedback.replies import reply
from tests.test_pipeline import FakeProvider, submit

MODEL = "feedback.deepseek.model"
PRICES = {
    "feedback.deepseek.price_input": 500_000,
    "feedback.deepseek.price_output": 2_000_000,
    "feedback.deepseek.price_cached_input": 10_000,
}
NEW = {MODEL: "deepseek-next"} | PRICES


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """The settings every feedback client was made with. No network: a model called "bad..." does not exist."""
    monkeypatch.setenv("AISR_ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("AISR_DEEPSEEK_API_KEY", "fake")
    monkeypatch.setenv("AISR_FEEDBACK_PROVIDERS", "deepseek,template")
    get_settings.cache_clear()
    seen = []

    def builder(name):
        class Client:
            def __init__(self, s):
                self.name, self.model = name, getattr(s, f"{name}_model")
                seen.append((name, self.model, getattr(s, f"{name}_price_output_micro_usd")))

            def ping(self):
                if self.model.startswith("bad"):
                    raise FeedbackError("HTTP 404", "not_found")
                return 3

            def generate(self, data):
                text = "Great job!" if self.model.startswith("rude") else reply()
                if self.model.startswith("bad"):
                    raise FeedbackError("HTTP 404", "not_found")
                return FeedbackResult(text, name, 0, 1, 1, 1, name)

        return Client

    monkeypatch.setattr(service, "BUILDERS", {n: builder(n) for n in ("anthropic", "deepseek", "openai")})
    monkeypatch.setattr(runtime, "BUILDERS", service.BUILDERS)
    return seen


def patch(client, version, changes):
    return client.patch(
        "/admin/settings", json={"version": version, "changed_by": "owner", "changes": changes}, headers=ADMIN
    )


def uncharged(db):
    db.rollback()
    return [(u.provider, u.kind, u.micro_usd) for u in db.scalars(select(UnchargedSpend))]


def test_a_new_model_is_tried_once_with_its_prices_and_the_call_is_counted(client, db, asked):
    r = patch(client, 0, NEW)
    assert r.status_code == 200 and r.json()["settings"][MODEL]["value"] == "deepseek-next"
    assert asked == [("deepseek", "deepseek-next", 2_000_000)]
    assert uncharged(db) == [("deepseek", "model_check", 3)]
    rows = client.get("/admin/providers", headers=ADMIN).json()["providers"]
    assert {p["id"]: p.get("model") for p in rows}["deepseek"] == "deepseek-next"
    # the same again, or prices alone: nothing to prove
    assert patch(client, 1, NEW).json()["version"] == 1
    assert patch(client, 1, {"feedback.deepseek.price_output": 7}).json()["version"] == 2
    assert len(asked) == 1


def test_a_model_comes_with_all_its_prices(client, asked):
    r = patch(client, 0, {MODEL: "deepseek-next", "feedback.deepseek.price_input": 5})
    missing = ("feedback.deepseek.price_output", "feedback.deepseek.price_cached_input")
    assert (r.status_code, r.json()) == (422, {"errors": dict.fromkeys(missing, "required")})
    assert asked == []


def test_openai_follows_the_same_rules(client, db, monkeypatch, asked):
    model, prices = "feedback.openai.model", [f"feedback.openai.{p}" for p in runtime.PRICES["openai"]]
    new = {model: "openai-next"} | dict.fromkeys(prices, 9)
    assert len(prices) == 4
    r = patch(client, 0, new)
    assert (r.status_code, r.json()) == (409, {"code": "provider_not_configured", "settings": [model]})
    monkeypatch.setenv("AISR_OPENAI_API_KEY", "fake")
    get_settings.cache_clear()
    r = patch(client, 0, {model: "openai-next"})
    assert (r.status_code, r.json()) == (422, {"errors": dict.fromkeys(prices, "required")})
    assert asked == []
    for _ in range(4):
        assert patch(client, 0, new | {model: "bad"}).json()["code"] == "model_not_working"
    r = patch(client, 0, new)
    assert r.status_code == 200 and r.json()["settings"][model]["value"] == "openai-next"
    assert asked[-1] == ("openai", "openai-next", 9) and uncharged(db) == [("openai", "model_check", 3)]
    assert patch(client, 1, new | {model: "openai-later"}).json()["code"] == "too_many_checks"


def test_a_model_that_does_not_answer_is_not_saved(client, db):
    r = patch(client, 0, NEW | {MODEL: "bad-name"})
    assert (r.status_code, r.json()) == (409, {"code": "model_not_working", "settings": [MODEL]})
    assert client.get("/admin/settings", headers=ADMIN).json()["version"] == 0
    assert uncharged(db) == []


def test_going_back_to_the_env_model_is_tried_too(client, asked):
    patch(client, 0, NEW)
    r = patch(client, 1, dict.fromkeys(NEW))
    model = r.json()["settings"][MODEL]
    assert (r.json()["version"], model["value"], model["source"]) == (2, "deepseek-flash", "env")
    assert asked[-1] == ("deepseek", "deepseek-flash", 1_200_000)


def test_five_tries_an_hour_for_each_provider(client, db):
    for _ in range(5):
        assert patch(client, 0, NEW | {MODEL: "bad"}).status_code == 409
    r = patch(client, 0, NEW)
    assert (r.status_code, r.json()) == (429, {"code": "too_many_checks", "settings": [MODEL]})
    names = ("model", "price_input", "price_output", "price_cached_input", "price_cache_write")
    other = {f"feedback.anthropic.{n}": "claude-next" if n == "model" else 1 for n in names}
    assert patch(client, 0, other).status_code == 200
    db.execute(
        text("UPDATE provider_health SET model_checks_from = :t"), {"t": datetime.now(UTC) - timedelta(minutes=61)}
    )
    db.commit()
    assert patch(client, 1, NEW).status_code == 200


def test_without_a_key_a_model_cannot_be_tried(client, monkeypatch, asked):
    monkeypatch.setenv("AISR_DEEPSEEK_API_KEY", "")
    get_settings.cache_clear()
    r = patch(client, 0, NEW)
    assert (r.status_code, r.json()) == (409, {"code": "provider_not_configured", "settings": [MODEL]})
    assert asked == []


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        (MODEL, "", "wrong_type"),
        (MODEL, "a b", "wrong_type"),
        (MODEL, 5, "wrong_type"),
        (MODEL, "a" * 101, "too_long"),
        ("feedback.deepseek.price_input", 0, "out_of_range"),
        ("feedback.deepseek.price_input", 100_000_001, "out_of_range"),
        ("feedback.deepseek.price_input", 1.5, "wrong_type"),
        ("feedback.deepseek.price_input", True, "wrong_type"),
        ("feedback.deepseek.price_cache_write", 5, "unknown_setting"),  # it has no such price
    ],
)
def test_wrong_values(client, name, value, code):
    r = patch(client, 0, {name: value})
    assert (r.status_code, r.json()) == (422, {"errors": {name: code}})


def test_each_ledger_row_names_the_model_and_the_settings(client, tenant, db):
    def mark(attempt):
        submit(client, tenant, attempt=attempt)
        assert jobs.run_once(db, AssessmentPipeline(FakeProvider(), get_storage(), settings=runtime.current))
        row = db.scalar(select(UsageEntry).where(UsageEntry.idempotency_key == attempt))
        return row.feedback_provider, row.feedback_model, row.settings_version

    assert mark("a-1") == ("deepseek", "deepseek-flash", 0)
    assert patch(client, 0, NEW).status_code == 200
    assert mark("a-2") == ("deepseek", "deepseek-next", 1)
    assert patch(client, 1, {"feedback.chain": []}).status_code == 200
    assert mark("a-3") == ("template", "", 2)


def test_the_panels_test_button_asks_the_model_in_use(client, monkeypatch):
    patch(client, 0, NEW)
    seen = []
    monkeypatch.setattr(DeepSeekFeedbackClient, "ping", lambda self: seen.append(self.model) or 0)
    monkeypatch.setattr(provider_admin.balances, "read_soon", lambda *a: None)
    assert client.post("/admin/providers/deepseek/test", headers=ADMIN).json()["ok"] is True
    assert seen == ["deepseek-next"]


def test_real_clients_take_every_setting():
    env = get_settings()
    for provider, prices in runtime.PRICES.items():
        used = dict.fromkeys(prices.values(), 7) | {f"{provider}_model": "m", f"{provider}_api_key": "fake"}
        client = provider_admin.build_client(provider, env.model_copy(update=used))
        assert client.model == "m" and set(client._prices) == {7} and len(client._prices) == len(prices)


@pytest.mark.parametrize(
    ("model", "code", "cost"),
    [("deepseek-next", None, 1), ("rude", "answer_not_usable", 1), ("bad", "model_not_working", 0)],
)
def test_a_new_model_can_be_asked_for_a_whole_answer(client, db, model, code, cost):
    body = {"version": 0, "changed_by": "owner", "changes": NEW | {MODEL: model}, "check_answer": True}
    r = client.patch("/admin/settings", json=body, headers=ADMIN)
    assert r.status_code == (409 if code else 200)
    if code:
        assert r.json() == {"code": code, "settings": [MODEL]}
    assert uncharged(db) == ([("deepseek", "model_check", cost)] if cost else [])  # paid for, usable or not


def test_the_short_check_does_not_judge_the_answer(client):
    assert patch(client, 0, NEW | {MODEL: "rude"}).status_code == 200


def test_the_sample_reading_is_not_in_the_prompt():
    assert runtime.SAMPLE.reference_text not in SYSTEM_PROMPT

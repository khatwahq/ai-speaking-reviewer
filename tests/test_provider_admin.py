"""Provider status, health recording and the connection test. Fake transports only: no real call."""

import json
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import httpx2
import pytest
from sqlalchemy import select, text

from speaking_reviewer import health, jobs
from speaking_reviewer.api import provider_admin
from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackInput, FeedbackResult
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import DeepSeekFeedbackClient, FeedbackError
from speaking_reviewer.feedback.prompt import SCHEMA
from speaking_reviewer.feedback.service import FeedbackChain
from speaking_reviewer.models import ProviderHealth, UnchargedSpend, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.base import ProviderAuthError, ProviderPermanentError, ProviderTransientError
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.feedback.replies import reply
from tests.test_pipeline import FakeProvider, submit

AZ, AN, DS = "az-0123456789-azur", "sk-ant-0123456789-clau", "sk-0123456789-deep"


@pytest.fixture
def configure(monkeypatch):
    def _set(**kw):
        s = Settings(_env_file=None, admin_key="test-admin-key", key_pepper="p", **kw)
        monkeypatch.setattr(provider_admin, "get_settings", lambda: s)

    return _set


def _list(client):
    r = client.get("/admin/providers", headers=ADMIN)
    assert r.status_code == 200, r.text
    return {p["id"]: p for p in r.json()["providers"]}, r.text


def test_status_shows_settings_but_never_a_key(client, configure):
    configure(
        azure_speech_key=AZ, azure_speech_region="southafricanorth", anthropic_api_key=AN, deepseek_api_key="short-key"
    )
    providers, raw = _list(client)
    assert providers["azure_speech"] == {
        "id": "azure_speech",
        "configured": True,
        "key_last4": "azur",
        "role": "primary",
        "region": "southafricanorth",
        "model": None,
        "prosody": None,
        "price_micro_usd_per_hour": 1_000_000,
        "prosody_extra_micro_usd_per_hour": 300_000,
        "prosody_locales": ["en-US"],
        "tier": "S0",
        "tier_setting": "S0",
        "free_cap_ms": None,
        "free_guard_ms": None,
        "free_used_ms": None,
        "throttled_24h": None,
        "free_error_code": None,
        "free_error_at": None,
        "last_ok_at": None,
        "last_error_at": None,
        "last_error_code": None,
        "throttled_since": None,
        "waiting": 0,
        "waiting_since": None,
    }
    an, ds = providers["anthropic"], providers["deepseek"]
    assert (an["role"], an["model"], an["key_last4"]) == ("primary", "claude-haiku-5-5", "clau")
    assert (ds["role"], ds["configured"], ds["key_last4"]) == ("fallback", True, None)  # too short to show any of it
    assert AZ not in raw and AN not in raw and "short-key" not in raw


def test_roles_follow_the_chain_and_unset_keys_are_not_configured(client, configure):
    configure(provider="stub", feedback_providers="deepseek,template,anthropic", azure_speech_key=AZ)
    providers, _ = _list(client)
    assert {k: v["role"] for k, v in providers.items()} == {
        "azure_speech": "off",
        "anthropic": "off",  # listed after the template: never called
        "deepseek": "primary",
    }
    assert not any(p["configured"] for p in providers.values())  # azure has a key but no region


def test_openai_is_listed_only_once_it_is_used(client, configure):
    day = {"from": "2026-12-01", "to": "2026-12-02"}

    def ids():
        routes = ("/admin/providers", "/admin/providers/balances")
        return [[p["id"] for p in client.get(r, headers=ADMIN).json()["providers"]] for r in routes]

    configure()
    assert not any("openai" in found for found in ids())  # the panel in production refuses a list with an unknown id
    spend = client.get("/admin/reports/provider-spend", params=day, headers=ADMIN).json()["providers"]
    assert [p["id"] for p in spend] == ["azure_speech", "anthropic", "deepseek"]
    configure(openai_api_key="openai-key-openai-key")
    row = _list(client)[0]["openai"]
    assert (row["role"], row["model"], row["key_last4"]) == ("off", "gpt-6-luna", "-key")
    assert all("openai" in found for found in ids())
    configure(openai_api_key="openai-key-openai-key", feedback_providers="openai,anthropic")
    assert _list(client)[0]["openai"]["role"] == "primary"
    money = client.get("/admin/providers/balances", headers=ADMIN).json()["providers"][-1]
    assert (money["id"], money["billing"], money["balance"]) == ("openai", "prepaid", None)


def test_admin_key_is_required(client, tenant):
    assert client.get("/admin/providers", headers=tenant["headers"]).status_code in (401, 403)
    assert client.post("/admin/providers/anthropic/test", headers=tenant["headers"]).status_code in (401, 403)


class Pinger:
    def __init__(self, error=None):
        self.error, self.calls = error, 0

    def ping(self):
        self.calls += 1
        if self.error:
            raise self.error
        return 3


def test_connection_test_records_the_outcome_and_runs_once_a_minute(client, configure, monkeypatch, db):
    configure(anthropic_api_key=AN)
    good, bad = Pinger(), Pinger(FeedbackError("secret provider text", "no_credit"))
    monkeypatch.setattr(provider_admin, "build_client", lambda p, s: good)
    url = "/admin/providers/anthropic/test"
    r = client.post(url, headers=ADMIN)
    assert r.status_code == 200 and (r.json()["ok"], r.json()["code"]) == (True, None)
    again = client.post(url, headers=ADMIN)
    assert again.status_code == 429 and again.headers["retry-after"] == "60" and good.calls == 1

    db.execute(text("UPDATE provider_health SET last_test_at = last_test_at - interval '61 seconds'"))
    db.commit()
    monkeypatch.setattr(provider_admin, "build_client", lambda p, s: bad)
    r = client.post(url, headers=ADMIN)
    assert (r.json()["ok"], r.json()["code"]) == (False, "no_credit") and "secret" not in r.text
    p = _list(client)[0]["anthropic"]
    assert p["last_ok_at"] and p["last_error_at"] and p["last_error_code"] == "no_credit"
    assert db.scalars(select(UsageEntry)).all() == []  # charged to nobody
    spent = [(u.provider, u.kind, u.micro_usd) for u in db.scalars(select(UnchargedSpend))]
    assert spent == [("anthropic", "connection_test", 3)]  # the failed one cost nothing

    assert client.post("/admin/providers/deepseek/test", headers=ADMIN).status_code == 409  # no key
    assert client.post("/admin/providers/openai/test", headers=ADMIN).status_code == 409
    assert client.post("/admin/providers/gemini/test", headers=ADMIN).status_code == 422


def _azure(handler):
    return AzurePronunciationProvider(AZ, "southafricanorth", transport=httpx.MockTransport(handler))


def _deepseek(handler):
    return DeepSeekFeedbackClient(DS, transport=httpx.MockTransport(handler))


def _claude(handler):
    http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))
    return AnthropicFeedbackClient(AN, sdk=anthropic.Anthropic(api_key=AN, max_retries=0, http_client=http))


def test_pings_are_the_smallest_call_with_the_real_parameters():
    seen = []

    def azure(req):
        seen.append(req)
        return httpx.Response(200, json={"RecognitionStatus": "InitialSilenceTimeout"})

    def deepseek(req):
        seen.append(req)
        return httpx.Response(200, json={"choices": [], "usage": {}})

    def claude(req):
        seen.append(req)
        usage = {"input_tokens": 9, "output_tokens": 1}
        body = {"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": []}
        return httpx2.Response(200, json={**body, "stop_reason": "max_tokens", "usage": usage})

    # One second at $1 an hour; no usage reported; 9 input + 1 output tokens, rounded up.
    assert (_azure(azure).ping(), _deepseek(deepseek).ping(), _claude(claude).ping()) == (278, 0, 2)
    assert seen[0].url.host == "southafricanorth.stt.speech.microsoft.com" and len(seen[0].content) < 33_000
    ds, an = json.loads(seen[1].content), json.loads(seen[2].content)
    assert ds["max_tokens"] == an["max_tokens"] == 1
    assert an["thinking"] == {"type": "disabled"} and an["output_config"]["effort"] == "low"
    assert an["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "auth"),
        (402, "no_credit"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "server_error"),
        (400, "rejected"),
    ],
)
def test_http_failures_map_to_fixed_codes(status, code):
    for make, response in ((_azure, httpx.Response), (_deepseek, httpx.Response), (_claude, httpx2.Response)):
        with pytest.raises(Exception) as ei:
            make(lambda req, response=response: response(status, json={})).ping()
        assert ei.value.code == code, make.__name__


def test_timeouts_and_network_errors_map_to_fixed_codes():
    for make, lib in ((_azure, httpx), (_deepseek, httpx), (_claude, httpx2)):
        for error, code in ((lib.ReadTimeout, "timeout"), (lib.ConnectError, "network")):

            def fail(req, error=error):
                raise error("x", request=req)

            with pytest.raises(Exception) as ei:
                make(fail).ping()
            assert ei.value.code == code, (make.__name__, code)


def test_chain_reports_every_call_it_made():
    seen = []

    class Down:
        name = "anthropic"

        def generate(self, data):
            raise FeedbackError("x", "timeout")

    class Up:
        name = "deepseek"

        def generate(self, data):
            return FeedbackResult(reply(), "deepseek")

    data = FeedbackInput(80, 80, 100, "a", "a")
    assert FeedbackChain([Down(), Up()], lambda *a: seen.append(a)).generate(data).source == "deepseek"
    assert seen == [("anthropic", "timeout"), ("deepseek", None)]


class Broken(FakeProvider):
    name = "azure"

    def __init__(self, error):
        super().__init__()
        self.error = error

    def assess(self, *args, **kwargs):
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ProviderAuthError("x", "auth"), "auth"),
        (ProviderTransientError("x", "timeout"), "timeout"),
        (ProviderPermanentError("no speech in the recording"), None),  # the student's audio, not the provider
    ],
)
def test_the_worker_records_real_provider_failures_only(client, tenant, db, error, expected):
    submit(client, tenant)
    jobs.run_once(db, AssessmentPipeline(Broken(error), get_storage(), observe=health.record))
    row = db.get(ProviderHealth, "azure_speech")
    assert (row.last_error_code if row else None) == expected


def test_recording_never_raises(monkeypatch):
    def down():
        raise RuntimeError("database down")
        yield

    monkeypatch.setattr(health, "get_session", down)
    health.record("anthropic", None)


def test_a_later_success_keeps_the_last_error(db):
    health.record("deepseek", "timeout")
    health.record("deepseek", None)
    row = db.get(ProviderHealth, "deepseek")
    assert row.last_error_code == "timeout" and row.last_ok_at >= row.last_error_at
    assert datetime.now(UTC) - row.last_ok_at < timedelta(minutes=1)

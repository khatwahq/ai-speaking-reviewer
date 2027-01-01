"""Azure's tier, guard and prices from the panel, and how many recordings wait."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from speaking_reviewer import jobs, runtime
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.models import Assessment, AssessmentStatus, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import ProviderInUse, ProviderTransientError, ProviderWaitError, registry
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.azure_free import AzureFreeTier
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.providers.test_azure_free import FREE, MIN, PAID, Azure, _use
from tests.test_pipeline import FakeFeedback, FakeProvider, submit

TIER, GUARD = "azure.tier", "azure.free_guard_minutes"


@pytest.fixture(autouse=True)
def azure(monkeypatch):
    monkeypatch.setenv("AISR_AZURE_SPEECH_REGION", "testregion")
    monkeypatch.setenv("AISR_AZURE_SPEECH_KEY", PAID)
    monkeypatch.setenv("AISR_AZURE_SPEECH_KEY_FREE", FREE)
    get_settings.cache_clear()
    fake = Azure()

    def build(key, region, *, timeout, prices, endpoint):
        transport = httpx.MockTransport(fake)
        return AzurePronunciationProvider(key, region, timeout=timeout, prices=prices, transport=transport)

    monkeypatch.setattr(registry, "AzurePronunciationProvider", build)
    return fake


@pytest.fixture
def mark(client, tenant, db):
    """Marks one recording as a running worker would, with whatever the panel says now."""
    provider_for = ProviderInUse()

    def _mark(attempt, now=None):
        submit(client, tenant, attempt=attempt)
        worker = {"settings": runtime.current, "provider_for": provider_for}
        jobs.run_once(db, AssessmentPipeline(FakeProvider(), get_storage(), FakeFeedback(), **worker), now)
        query = select(Assessment).where(Assessment.attempt_id == attempt).execution_options(populate_existing=True)
        return db.scalars(query).one()

    return _mark


def patch(client, version, changes):
    body = {"version": version, "changed_by": "owner", "changes": changes}
    return client.patch("/admin/settings", json=body, headers=ADMIN)


def row(client):
    return client.get("/admin/providers", headers=ADMIN).json()["providers"][0]


def test_a_running_worker_changes_the_tier_with_the_next_recording(client, azure, mark):
    assert mark("a").status == AssessmentStatus.DONE
    assert patch(client, 0, {TIER: "F0"}).status_code == 200
    assert mark("b").status == AssessmentStatus.DONE
    assert patch(client, 1, {TIER: None}).status_code == 200
    assert mark("c").status == AssessmentStatus.DONE
    assert azure.tiers == ["S0", "F0", "S0"]


def test_a_guard_below_the_used_minutes_stops_and_a_higher_one_goes_on(client, db, azure, mark):
    _use(db, 100 * MIN)
    patch(client, 0, {TIER: "F0", GUARD: 90})
    job = mark("a")
    assert (job.status, job.waiting, azure.tiers) == (AssessmentStatus.QUEUED, True, [])
    seen = row(client)
    assert (seen["tier"], seen["free_guard_ms"], seen["free_used_ms"]) == ("F0", 90 * MIN, 100 * MIN)
    assert (seen["waiting"], datetime.fromisoformat(seen["waiting_since"])) == (1, job.created_at)
    patch(client, 1, {GUARD: 200})
    assert mark("b").status == AssessmentStatus.DONE


def test_the_cost_uses_the_prices_of_that_moment_and_old_rows_stay(client, db, mark):
    def cost(attempt):
        entry = db.scalar(select(UsageEntry).where(UsageEntry.idempotency_key == attempt))
        db.refresh(entry)
        return entry.speech_cost_micro_usd, entry.settings_version

    mark("a")
    first = cost("a")
    assert first[1] == 0
    patch(client, 0, {"azure.price_per_hour": 2_000_000})
    mark("b")
    assert cost("b")[1] == 1 and abs(cost("b")[0] - 2 * first[0]) <= 1
    assert cost("a") == first
    assert row(client)["price_micro_usd_per_hour"] == 2_000_000


@pytest.mark.parametrize(
    ("missing", "refused", "allowed"),
    [("AISR_AZURE_SPEECH_KEY_FREE", ("F0", "auto"), "S0"), ("AISR_AZURE_SPEECH_KEY", ("S0", "auto"), "F0")],
)
def test_a_tier_without_its_key_is_refused(client, monkeypatch, missing, refused, allowed):
    monkeypatch.setenv(missing, "")
    get_settings.cache_clear()
    for tier in refused:
        r = patch(client, 0, {TIER: tier})
        assert (r.status_code, r.json()) == (409, {"code": "provider_not_configured", "settings": [TIER]})
    assert patch(client, 0, {TIER: allowed}).status_code == 200


def test_a_worker_without_the_key_lets_recordings_wait_and_alerts(client, monkeypatch, mark, caplog):
    patch(client, 0, {TIER: "F0"})
    monkeypatch.setenv("AISR_AZURE_SPEECH_KEY_FREE", "")  # taken away after it was chosen
    get_settings.cache_clear()
    for n in range(jobs.MAX_RUNS + 2):
        job = mark("a", datetime.now(UTC) + timedelta(hours=n, minutes=1))
        assert (job.status, job.waiting) == (AssessmentStatus.QUEUED, True)  # never failed
    assert "OPS_ALERT the chosen provider settings cannot be used" in caplog.text


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        (TIER, "F1", "not_a_choice"),
        (TIER, 0, "wrong_type"),
        (GUARD, 301, "out_of_range"),
        (GUARD, 0, "out_of_range"),
        (GUARD, "280", "wrong_type"),
        ("azure.price_per_hour", 20_000_001, "out_of_range"),
        ("azure.prosody_extra_per_hour", 0, "out_of_range"),
    ],
)
def test_wrong_values(client, name, value, code):
    r = patch(client, 0, {name: value})
    assert (r.status_code, r.json()) == (422, {"errors": {name: code}})


def test_the_provider_is_kept_until_a_setting_it_needs_changes():
    env = get_settings()
    in_use = ProviderInUse()
    first = in_use(env)
    assert in_use(env.model_copy(update={"feedback_providers": "template", "settings_version": 9})) is first
    free = in_use(env.model_copy(update={"azure_speech_tier": "F0"}))
    assert isinstance(free, AzureFreeTier) and in_use(env.model_copy(update={"azure_speech_tier": "F0"})) is free
    assert isinstance(in_use(Settings(_env_file=None, provider="stub")), registry.StubProvider)


def test_waiting_counts_only_recordings_whose_last_try_was_not_taken(client, tenant, db):
    def run(error, minutes):
        pipe = AssessmentPipeline(FakeProvider(error=error), get_storage(), FakeFeedback())
        jobs.run_once(db, pipe, datetime.now(UTC) + timedelta(minutes=minutes))
        return row(client)["waiting"]

    submit(client, tenant)
    assert row(client)["waiting"] == 0  # only new
    assert run(ProviderWaitError("429", "rate_limited"), 1) == 1
    assert run(ProviderTransientError("HTTP 500", "server_error"), 30) == 0  # Azure takes calls again
    assert run(None, 60) == 0

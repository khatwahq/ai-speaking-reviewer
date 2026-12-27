"""The free tier: one call at a time, minutes reserved before the call, and a recording that waits is never lost."""

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from speaking_reviewer import health, jobs, uncharged
from speaking_reviewer.api import provider_admin
from speaking_reviewer.config import Settings
from speaking_reviewer.models import Assessment, AssessmentStatus, AzureFreeUsage, ProviderHealth, UsageEntry
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import (
    ProviderAuthError,
    ProviderPermanentError,
    ProviderTransientError,
    ProviderWaitError,
    azure_free,
    get_provider,
)
from speaking_reviewer.providers.audio import prepare_audio
from speaking_reviewer.providers.azure import AzurePronunciationProvider
from speaking_reviewer.providers.azure_free import AzureFreeTier, month_start, throttled_24h, used_ms
from speaking_reviewer.storage import get_storage
from tests.conftest import ADMIN
from tests.test_pipeline import SPEECH, FakeFeedback, submit

FREE, PAID = "free-key-free-key-free", "paid-key-paid-key-paid"
CLIP_MS = prepare_audio(SPEECH)[1]
MIN = 60_000


class Azure:
    """Both resources behind one fake transport; `free` is the status F0 answers with."""

    def __init__(self, free=200, paid=200):
        self.status = {FREE: free, PAID: paid}
        self.calls = []
        self.in_flight = self.most_in_flight = 0
        self.guard = threading.Lock()
        self.seconds = 0.0

    def __call__(self, request):
        key = request.headers["Ocp-Apim-Subscription-Key"]
        with self.guard:
            self.calls.append(("F0" if key == FREE else "S0", request))
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        time.sleep(self.seconds)
        with self.guard:
            self.in_flight -= 1
        best = {"Display": "The.", "AccuracyScore": 70.0, "FluencyScore": 80.0, "CompletenessScore": 67.0, "Words": []}
        return httpx.Response(self.status[key], json={"RecognitionStatus": "Success", "NBest": [best]})

    @property
    def tiers(self):
        return [tier for tier, _ in self.calls]

    def tier(self, setting="F0", guard_ms=280 * MIN):
        def build(key):
            return AzurePronunciationProvider(key, "testregion", transport=httpx.MockTransport(self))

        return AzureFreeTier(build(FREE), build(PAID) if setting == "auto" else None, guard_ms)


def _assess(provider):
    return provider.assess(SPEECH, "wav", "the", "en-US")


def _use(db, ms, at=None, kind="reserved"):
    db.add(AzureFreeUsage(kind=kind, ms=ms, created_at=at or datetime.now(UTC)))
    db.commit()


def _run(db, provider, now=None):
    jobs.run_once(db, AssessmentPipeline(provider, get_storage(), FakeFeedback(), lost=uncharged.record), now)
    return db.scalars(select(Assessment).execution_options(populate_existing=True)).one()


def test_a_free_call_costs_nothing_and_its_minutes_are_kept(client, tenant, db):
    submit(client, tenant)
    job = _run(db, Azure().tier())
    assert job.status == AssessmentStatus.DONE
    entry = db.scalars(select(UsageEntry)).one()
    assert (entry.billed_ms, entry.speech_cost_micro_usd, entry.cost_micro_usd) == (CLIP_MS, 0, 7)  # 7: the feedback
    assert used_ms(db) == CLIP_MS


def test_the_guard_is_exact(db):
    azure = Azure()
    provider = azure.tier(guard_ms=2 * CLIP_MS)
    _assess(provider)
    _assess(provider)  # exactly the guard
    with pytest.raises(ProviderWaitError):
        _assess(provider)
    assert azure.tiers == ["F0", "F0"] and used_ms(db) == 2 * CLIP_MS


def test_many_callers_get_one_call_at_a_time_and_never_pass_the_guard(db):
    azure, waited = Azure(), []
    azure.seconds = 0.05
    providers = [azure.tier(guard_ms=4 * CLIP_MS) for _ in range(6)]  # as six workers

    def work(provider):
        try:
            _assess(provider)
        except ProviderWaitError as exc:
            waited.append(exc)

    threads = [threading.Thread(target=work, args=(p,)) for p in providers]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert (azure.most_in_flight, len(azure.calls), len(waited)) == (1, 4, 2)


def test_a_call_waits_for_its_turn_only_so_long(db, monkeypatch):
    monkeypatch.setattr(azure_free, "LOCK_WAIT_SECONDS", 0.1)
    db.execute(text(f"SELECT pg_advisory_xact_lock({azure_free.LOCK})"))
    azure = Azure()
    with pytest.raises(ProviderWaitError) as ei:
        _assess(azure.tier())
    assert ei.value.delay_seconds == 5 and azure.calls == []
    assert _assess(azure.tier("auto")).raw_cost_micro_usd > 0 and azure.tiers == ["S0"]
    db.rollback()  # the other worker finished, or died
    assert _assess(azure.tier()).raw_cost_micro_usd == 0


def test_at_the_guard_a_recording_waits_and_is_marked_after_the_change_to_s0(client, tenant, db):
    submit(client, tenant)
    _use(db, 280 * MIN)
    azure, now = Azure(), datetime.now(UTC)
    for _ in range(jobs.MAX_RUNS + 3):  # far more tries than a failing attempt gets
        job = _run(db, azure.tier(), now)
        assert job.status == AssessmentStatus.QUEUED and job.result is None
        now = job.next_run_at + timedelta(seconds=1)
    assert azure.calls == [] and db.scalars(select(UsageEntry)).all() == []
    paid = AzurePronunciationProvider(PAID, "testregion", transport=httpx.MockTransport(azure))
    assert _run(db, paid, now).status == AssessmentStatus.DONE
    assert len(db.scalars(select(UsageEntry)).all()) == 1


@pytest.mark.parametrize(("status", "kind"), [(429, "throttled"), (403, "refused"), (401, "refused"), (402, "refused")])
def test_a_refusal_by_f0_waits_and_gives_the_minutes_back(client, tenant, db, status, kind):
    submit(client, tenant)
    azure, now = Azure(free=status), datetime.now(UTC)
    for _ in range(jobs.MAX_RUNS + 3):
        job = _run(db, azure.tier(), now)
        assert job.status == AssessmentStatus.QUEUED
        now = job.next_run_at + timedelta(seconds=1)
    assert used_ms(db) == 0
    assert {r.kind for r in db.scalars(select(AzureFreeUsage))} == {"reserved", kind}
    assert throttled_24h(db) == (jobs.MAX_RUNS + 3 if status == 429 else 0)
    azure.status[FREE] = 200
    assert _run(db, azure.tier(), now).status == AssessmentStatus.DONE
    assert len(db.scalars(select(UsageEntry)).all()) == 1


def test_a_timeout_keeps_the_minutes_counted(db):
    def slow(request):
        raise httpx.ReadTimeout("x", request=request)

    free = AzurePronunciationProvider(FREE, "testregion", transport=httpx.MockTransport(slow))
    with pytest.raises(Exception) as ei:
        _assess(AzureFreeTier(free, None, 280 * MIN))
    assert ei.value.code == "timeout" and not isinstance(ei.value, ProviderWaitError)
    assert used_ms(db) == CLIP_MS


@pytest.mark.parametrize("status", [429, 403])
def test_auto_moves_a_refused_call_to_s0_once_and_leaves_f0_alone(client, tenant, db, status):
    submit(client, tenant)
    azure = Azure(free=status)
    provider = azure.tier("auto")
    assert _run(db, provider).status == AssessmentStatus.DONE
    entry = db.scalars(select(UsageEntry)).one()
    assert entry.speech_cost_micro_usd > 0 and azure.tiers == ["F0", "S0"]
    _assess(provider)
    assert azure.tiers == ["F0", "S0", "S0"]  # F0 is not asked again before every attempt


def test_auto_with_both_keys_wrong_waits(client, tenant, db):
    submit(client, tenant)
    job = _run(db, Azure(free=401, paid=401).tier("auto"))
    assert job.status == AssessmentStatus.QUEUED and db.scalars(select(UsageEntry)).all() == []


def test_auto_changes_at_the_guard_logs_it_once_and_sends_the_same_request(db, caplog):
    azure = Azure()
    provider = azure.tier("auto", guard_ms=2 * CLIP_MS)
    with caplog.at_level(logging.INFO):
        free, _, paid, _ = (_assess(provider) for _ in range(4))
    assert azure.tiers == ["F0", "F0", "S0", "S0"]
    assert [r.getMessage() for r in caplog.records if "now using tier" in r.getMessage()] == [
        "azure: now using tier F0 (was not started)",
        "azure: now using tier S0 (was F0)",
    ]
    assert FREE not in caplog.text and PAID not in caplog.text
    (_, a), (_, b) = azure.calls[0], azure.calls[2]
    assert (a.url, a.content) == (b.url, b.content)
    assert a.headers["Pronunciation-Assessment"] == b.headers["Pronunciation-Assessment"]
    assert free.words == paid.words and (free.raw_cost_micro_usd, paid.raw_cost_micro_usd > 0) == (0, True)


def test_the_month_is_the_utc_calendar_month(db):
    now = datetime(2027, 1, 31, 23, 59, 59, tzinfo=UTC)
    _use(db, 5, datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC))
    _use(db, 7, datetime(2027, 1, 1, tzinfo=UTC))
    _use(db, 11, datetime(2027, 2, 1, tzinfo=UTC))
    assert (used_ms(db, now), used_ms(db, now + timedelta(seconds=1))) == (7, 11)
    # 00:30 in Cairo on the 1st is still the old month.
    assert month_start(datetime.fromisoformat("2027-02-01T00:30:00+02:00")) == datetime(2027, 1, 1, tzinfo=UTC)


def test_a_new_month_frees_the_tier(client, tenant, db):
    submit(client, tenant)
    _use(db, 280 * MIN, month_start() - timedelta(seconds=1))
    assert _run(db, Azure().tier()).status == AssessmentStatus.DONE


def test_the_records_are_append_only(db):
    _use(db, 5)
    for sql in ("UPDATE azure_free_usage SET ms = 0", "DELETE FROM azure_free_usage", "TRUNCATE azure_free_usage"):
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(sql))
        db.rollback()


def _settings(**kw):
    return Settings(_env_file=None, admin_key="test-admin-key", key_pepper="p", azure_speech_region="r", **kw)


def test_the_setting_chooses_the_provider_and_needs_its_keys():
    assert isinstance(get_provider(settings=_settings(azure_speech_key=PAID)), AzurePronunciationProvider)
    f0 = get_provider(settings=_settings(azure_speech_tier="F0", azure_speech_key_free=FREE, azure_speech_key=PAID))
    assert isinstance(f0, AzureFreeTier) and f0.paid is None and f0.guard_ms == 280 * MIN  # F0 never pays
    auto = get_provider(settings=_settings(azure_speech_tier="auto", azure_speech_key_free=FREE, azure_speech_key=PAID))
    assert auto.paid is not None
    for kw in ({"azure_speech_tier": "F0", "azure_speech_key": PAID}, {"azure_speech_tier": "auto"}):
        with pytest.raises(ProviderPermanentError):  # the worker stops at startup, not at the first student
            get_provider(settings=_settings(**kw))
    with pytest.raises(ProviderPermanentError):
        get_provider(settings=_settings(azure_speech_tier="auto", azure_speech_key_free=FREE))
    with pytest.raises(RuntimeError, match="GUARD"):
        _settings(azure_free_guard_minutes=301).require_secrets()


def _row(client, monkeypatch, **kw):
    monkeypatch.setattr(provider_admin, "get_settings", lambda: _settings(**kw))
    r = client.get("/admin/providers", headers=ADMIN)
    assert FREE not in r.text and PAID not in r.text
    return next(p for p in r.json()["providers"] if p["id"] == "azure_speech")


def test_the_panel_sees_the_tier_and_the_minutes(client, db, monkeypatch):
    _use(db, 279 * MIN)
    _use(db, -MIN, kind="throttled")
    _use(db, -MIN, datetime.now(UTC) - timedelta(hours=25), kind="throttled")
    used = used_ms(db)
    both = {"azure_speech_key_free": FREE, "azure_speech_key": PAID}
    row = _row(client, monkeypatch, azure_speech_tier="auto", **both)
    assert (row["tier"], row["tier_setting"], row["configured"]) == ("F0", "auto", True)
    assert (row["free_cap_ms"], row["free_guard_ms"], row["free_used_ms"]) == (300 * MIN, 280 * MIN, used)
    assert row["throttled_24h"] == 1
    _use(db, 5 * MIN)
    assert _row(client, monkeypatch, azure_speech_tier="auto", **both)["tier"] == "S0"
    f0 = _row(client, monkeypatch, azure_speech_tier="F0", azure_speech_key_free=FREE)
    assert (f0["tier"], f0["configured"], f0["key_last4"]) == ("F0", True, "free")
    assert _row(client, monkeypatch, azure_speech_tier="auto", azure_speech_key_free=FREE)["configured"] is False


def test_the_connection_test_uses_the_free_tier_and_counts(db):
    azure = Azure()
    assert azure.tier().ping() == 0
    assert azure.tiers == ["F0"] and used_ms(db) == azure_free.PING_MS


def test_auto_reports_a_wrong_free_key_and_the_tier_really_used(db, client, monkeypatch):
    both = {"azure_speech_key_free": FREE, "azure_speech_key": PAID, "azure_speech_tier": "auto"}
    azure = Azure(free=401)
    _assess(azure.tier("auto"))
    row = _row(client, monkeypatch, **both)
    assert (row["tier"], row["free_error_code"]) == ("S0", "auth") and row["free_error_at"]
    azure.status[FREE] = 200
    _assess(azure.tier("auto"))
    row = _row(client, monkeypatch, **both)
    assert (row["tier"], row["free_error_code"], row["free_error_at"]) == ("F0", None, None)


def test_after_a_429_auto_shows_s0_only_while_f0_rests(db, client, monkeypatch):
    both = {"azure_speech_key_free": FREE, "azure_speech_key": PAID, "azure_speech_tier": "auto"}
    _assess(Azure(free=429).tier("auto"))
    assert _row(client, monkeypatch, **both)["tier"] == "S0"
    db.execute(text("UPDATE provider_health SET last_error_at = last_error_at - interval '11 minutes'"))
    db.commit()
    row = _row(client, monkeypatch, **both)
    assert (row["tier"], row["free_error_code"]) == ("F0", "rate_limited")


@pytest.mark.parametrize("setting", ["auto", "S0"])
def test_a_429_of_the_paid_tier_waits_too(client, tenant, db, setting):
    submit(client, tenant)
    azure, now = Azure(free=429, paid=429), datetime.now(UTC)
    for _ in range(jobs.MAX_RUNS + 3):
        provider = azure.tier("auto")
        job = _run(db, provider if setting == "auto" else provider.paid, now)
        assert job.status == AssessmentStatus.QUEUED
        now = job.next_run_at + timedelta(seconds=1)
    azure.status[PAID] = 200
    assert _run(db, azure.tier("auto").paid, now).status == AssessmentStatus.DONE


def test_the_connection_test_at_the_guard_says_waiting_and_records_no_error(client, db, monkeypatch):
    _use(db, 280 * MIN)
    f0 = {"azure_speech_tier": "F0", "azure_speech_key_free": FREE}
    monkeypatch.setattr(provider_admin, "get_settings", lambda: _settings(**f0))
    monkeypatch.setattr(provider_admin, "build_client", lambda *_: Azure().tier())
    r = client.post("/admin/providers/azure_speech/test", headers=ADMIN).json()
    assert (r["ok"], r["code"]) == (False, "waiting")
    assert _row(client, monkeypatch, **f0)["last_error_code"] is None


def test_one_shared_pause_instead_of_a_call_per_recording(client, tenant, db, caplog):
    for n in range(5):
        submit(client, tenant, attempt=f"a{n}")
    azure = Azure(paid=429)
    paid = azure.tier("auto").paid

    def round_():
        due = update(Assessment).where(Assessment.status == AssessmentStatus.QUEUED)
        assert db.execute(due.values(next_run_at=datetime.now(UTC))).rowcount in (0, 5)
        db.commit()
        pipe = AssessmentPipeline(paid, get_storage(), FakeFeedback(), observe=health.record, pause=health.SHARED_PAUSE)
        while jobs.run_once(db, pipe):
            pass

    def later(minutes):
        row = db.get(ProviderHealth, "azure_speech", populate_existing=True)
        row.throttled_since -= timedelta(minutes=minutes)
        row.paused_until -= timedelta(minutes=minutes)
        if row.throttle_alerted_at:
            row.throttle_alerted_at -= timedelta(minutes=minutes)
        db.commit()

    round_()
    round_()
    assert len(azure.calls) == 1  # five recordings, one call
    for _ in range(65):
        later(1)
        round_()
    assert len(azure.calls) == 66
    assert len([r for r in caplog.records if "OPS_ALERT azure_speech has answered 429" in r.getMessage()]) == 2
    row = client.get("/admin/providers", headers=ADMIN).json()["providers"][0]
    first = min(db.scalars(select(Assessment.created_at)))
    assert (row["waiting"], datetime.fromisoformat(row["waiting_since"])) == (5, first)
    assert datetime.now(UTC) - datetime.fromisoformat(row["throttled_since"]) > timedelta(minutes=64)
    statuses = select(Assessment.status).execution_options(populate_existing=True)
    assert set(db.scalars(statuses)) == {AssessmentStatus.QUEUED}  # nobody failed

    azure.status[PAID] = 200
    later(2)
    round_()
    round_()
    assert set(db.scalars(statuses)) == {AssessmentStatus.DONE}
    row = client.get("/admin/providers", headers=ADMIN).json()["providers"][0]
    assert (row["throttled_since"], row["waiting"], row["waiting_since"]) == (None, 0, None)


@pytest.mark.parametrize(("header", "seconds"), [("5", 60), ("120", 120), ("99999", 900), ("soon", 60), (None, 60)])
def test_retry_after_is_honoured_within_a_limit(header, seconds):
    headers = {"Retry-After": header} if header else {}
    http = httpx.MockTransport(lambda _: httpx.Response(429, headers=headers))
    with pytest.raises(ProviderWaitError) as ei:
        _assess(AzurePronunciationProvider(PAID, "testregion", transport=http))
    assert ei.value.delay_seconds == seconds


@pytest.mark.parametrize(
    ("error", "over"),
    [
        (ProviderPermanentError("no speech", None), False),  # refused by us: Azure was never asked
        (ProviderTransientError("timed out", "timeout"), False),  # no answer at all
        (ProviderTransientError("HTTP 500", "server_error"), True),
        (ProviderAuthError("HTTP 401", "auth"), True),
        (ProviderWaitError("no free minutes"), False),
    ],
)
def test_any_answer_but_a_429_ends_the_pause(client, tenant, db, error, over):
    class Broken:
        name = "azure"

        def assess(self, *a, **kw):
            raise error

    def paused():
        return db.get(ProviderHealth, "azure_speech", populate_existing=True).throttled_since is not None

    submit(client, tenant)
    health.start_pause("azure_speech", 0)  # it is over at once: this recording is the one that tries
    assert paused()
    jobs.run_once(db, AssessmentPipeline(Broken(), get_storage(), observe=health.record, pause=health.SHARED_PAUSE))
    assert paused() is not over


def test_silence_that_azure_heard_and_billed_ends_the_pause(client, tenant, db):
    silence = ProviderPermanentError("azure could not recognize speech")
    silence.cost_micro_usd = 5

    class Silent:
        name = "azure"

        def assess(self, *a, **kw):
            raise silence

    submit(client, tenant)
    health.start_pause("azure_speech", 0)
    jobs.run_once(db, AssessmentPipeline(Silent(), get_storage(), pause=health.SHARED_PAUSE))
    row = db.get(ProviderHealth, "azure_speech", populate_existing=True)
    assert (row.throttled_since, row.paused_until, row.last_ok_at) == (None, None, None)

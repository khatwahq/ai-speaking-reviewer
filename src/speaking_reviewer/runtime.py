"""Settings that the panel changes while the service runs (docs/RUNTIME_SETTINGS.md).

`.env` holds the defaults. Each change is one row of `setting_versions` with everything the panel has set so far, so the
newest row is the state and the table is the history. Read at the start of every recording and request: no cache.
"""

import logging
import re
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from speaking_reviewer import health, uncharged
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.feedback.deepseek import FeedbackError
from speaking_reviewer.feedback.models import FeedbackInput, WordError
from speaking_reviewer.feedback.service import BUILDERS, in_our_voice
from speaking_reviewer.feedback.voice import is_mostly_arabic
from speaking_reviewer.models import SettingVersion

log = logging.getLogger(__name__)
FEEDBACK_PROVIDERS = tuple(BUILDERS)
TIERS = ("F0", "S0", "auto")
PER_HOUR, MAX_HOUR = "micro_usd_per_hour", 20_000_000  # $20
MAX_PRICE = 100_000_000  # $100 per million tokens
# What the panel calls each price -> the field of Settings that holds it.
PRICES = {
    "anthropic": {
        "price_input": "anthropic_price_input_micro_usd",
        "price_output": "anthropic_price_output_micro_usd",
        "price_cached_input": "anthropic_price_cache_read_micro_usd",
        "price_cache_write": "anthropic_price_cache_write_micro_usd",
    },
    "deepseek": {
        "price_input": "deepseek_price_cache_miss_micro_usd",
        "price_output": "deepseek_price_output_micro_usd",
        "price_cached_input": "deepseek_price_cache_hit_micro_usd",
    },
    "openai": {
        "price_input": "openai_price_input_micro_usd",
        "price_output": "openai_price_output_micro_usd",
        "price_cached_input": "openai_price_cache_read_micro_usd",
        "price_cache_write": "openai_price_cache_write_micro_usd",
    },
}


@dataclass(frozen=True)
class Spec:
    """One setting. `check` returns the code of what is wrong with a value, or None."""

    type: str
    default: Callable[[Settings], Any]
    check: Callable[[Any], str | None]
    use: Callable[[Any], dict[str, Any]]  # the fields of Settings it replaces
    configured: Callable[[Any, Settings], bool] = lambda value, s: True
    safe: Any = None  # used instead of the default when the stored value is not valid and there is no last good one
    owner_only: bool = False
    unit: str | None = None
    min: int | None = None
    max: int | None = None
    choices: tuple[str, ...] | None = None


def _check_chain(value: Any) -> str | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "wrong_type"
    if any(v not in FEEDBACK_PROVIDERS for v in value):
        return "not_a_choice"
    return "repeated" if len(set(value)) < len(value) else None


def _check_model(value: Any) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", value):
        return "wrong_type"
    return "too_long" if len(value) > 100 else None


def _check_message(value: Any) -> str | None:
    if not isinstance(value, str) or any(unicodedata.category(c) in ("Cc", "Cs") for c in value):
        return "wrong_type"
    if not value.strip():
        return "required"
    if len(value) > 200:
        return "too_long"
    return None if is_mostly_arabic(value) else "not_arabic"


def _check_state(value: Any) -> str | None:
    if not isinstance(value, str):
        return "wrong_type"
    return None if value in ("on", "paused") else "not_a_choice"


def _check_tier(value: Any) -> str | None:
    if not isinstance(value, str):
        return "wrong_type"
    return None if value in TIERS else "not_a_choice"


def _has_tier_keys(tier: str, s: Settings) -> bool:
    free, paid = tier != "S0" and not s.azure_speech_key_free, tier != "F0" and not s.azure_speech_key
    return bool(s.azure_speech_region) and not free and not paid


def _whole(name: str, unit: str, most: int, least: int = 1, owner_only: bool = True) -> Spec:
    """A whole number from `least` to `most`, held by the field `name` of Settings."""

    def check(value: Any) -> str | None:
        if type(value) is not int:
            return "wrong_type"
        return None if least <= value <= most else "out_of_range"

    return Spec(
        type="integer",
        default=lambda s: getattr(s, name),
        check=check,
        use=lambda v: {name: v},
        owner_only=owner_only,
        unit=unit,
        min=least,
        max=most,
    )


def _model(provider: str) -> Spec:
    name = f"{provider}_model"
    return Spec(
        type="text",
        default=lambda s: getattr(s, name),
        check=_check_model,
        use=lambda v: {name: v},
        configured=lambda v, s: bool(getattr(s, f"{provider}_api_key")),  # without a key it cannot be tried
        owner_only=True,
        max=100,
    )


SPECS: dict[str, Spec] = {
    "service.state": Spec(
        type="choice",
        default=lambda s: s.service_state,
        check=_check_state,
        use=lambda v: {"service_state": v},
        safe="paused",  # someone meant to say something about paying, and we cannot read it
        choices=("on", "paused"),
    ),
    "service.message": Spec(
        type="text",
        default=lambda s: s.service_message,
        check=_check_message,
        use=lambda v: {"service_message": v},
        unit="characters",
        max=200,
    ),
    "feedback.chain": Spec(  # an empty list = only our template
        type="list",
        default=Settings.ai_chain,
        check=_check_chain,
        use=lambda v: {"feedback_providers": ",".join([*v, "template"])},
        configured=lambda v, s: all(getattr(s, f"{name}_api_key") for name in v),
        min=0,
        max=len(FEEDBACK_PROVIDERS),
        choices=FEEDBACK_PROVIDERS,
    ),
    "service.concurrency": _whole("service_concurrency", "recordings", 20, owner_only=False),
    "feedback.max_characters": _whole("feedback_max_characters", "characters", 480, least=420),
    "feedback.explained_words": _whole("feedback_explained_words", "words", 10, least=0),
    "azure.tier": Spec(
        type="choice",
        default=lambda s: s.azure_speech_tier,
        check=_check_tier,
        use=lambda v: {"azure_speech_tier": v},
        configured=_has_tier_keys,
        owner_only=True,
        choices=TIERS,
    ),
    "azure.free_guard_minutes": _whole("azure_free_guard_minutes", "minutes", 300),  # 300: Microsoft's own limit
    "azure.price_per_hour": _whole("azure_price_per_hour_micro_usd", PER_HOUR, MAX_HOUR),
    "azure.prosody_extra_per_hour": _whole("azure_prosody_extra_per_hour_micro_usd", PER_HOUR, MAX_HOUR),
    **{f"feedback.{p}.model": _model(p) for p in PRICES},
    **{
        f"feedback.{p}.{price}": _whole(name, "micro_usd_per_million_tokens", MAX_PRICE)
        for p, prices in PRICES.items()
        for price, name in prices.items()
    },
}


@dataclass(frozen=True)
class Runtime:
    settings: Settings  # .env with the panel's changes on top: what the service works with
    row: SettingVersion | None = None  # None: nothing was ever changed
    values: dict[str, Any] = field(default_factory=dict)  # in use, for every setting
    from_panel: frozenset[str] = frozenset()
    problems: dict[str, str] = field(default_factory=dict)  # stored values that cannot be used

    @property
    def version(self) -> int:
        return self.row.version if self.row else 0


class Refused(Exception):
    """Nothing was saved. `settings`: the names it is about."""

    def __init__(self, code: str, settings: list[str]) -> None:
        super().__init__(code)
        self.code, self.settings = code, settings


class NotValid(Exception):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("not valid")
        self.errors = errors


_last_good: dict[str, Any] = {}  # of this process: used while a stored value is not valid
_alerted: set[tuple[int, str]] = set()
_last_read: Settings | None = None  # used while the database is away


def forget() -> None:
    """Start as a new process does (tests)."""
    global _last_read
    _last_read = None
    _last_good.clear()
    _alerted.clear()


def read(db: Session, env: Settings | None = None) -> Runtime:
    env = env or get_settings()
    row = db.scalar(select(SettingVersion).order_by(SettingVersion.version.desc()).limit(1))
    stored = row.overrides if row else {}
    values, problems, used = {}, {}, {"settings_version": row.version if row else 0}
    from_panel = set()
    for name, spec in SPECS.items():
        if name not in stored:
            values[name] = spec.default(env)
            _last_good.pop(name, None)
            continue
        value = stored[name]
        if code := spec.check(value):  # edited by hand, or written by a newer version of this service
            problems[name] = code
            if (row.version, name) not in _alerted:
                _alerted.add((row.version, name))
                log.critical("OPS_ALERT setting %s in version %s cannot be used: %s", name, row.version, code)
            if name not in _last_good and spec.safe is None:
                values[name] = spec.default(env)
                continue
            value = _last_good.get(name, spec.safe)
        _last_good[name] = values[name] = value
        from_panel.add(name)
        used |= spec.use(value)
    return Runtime(env.model_copy(update=used), row, values, frozenset(from_panel), problems)


def current() -> Settings:
    """For the worker: the settings of this moment. While the database is away, the last ones it read."""
    global _last_read
    sessions = get_session()
    try:
        _last_read = read(next(sessions)).settings
    except SQLAlchemyError:
        if _last_read is None:
            raise
        log.warning("settings: the database did not answer, going on with the last ones")
    finally:
        sessions.close()
    return _last_read


def _new_models(changes: dict[str, Any], now: Runtime, env: Settings) -> list[str]:
    """The providers whose model this change replaces."""
    out = []
    for p in PRICES:
        name = f"feedback.{p}.model"
        if name in changes and (changes[name] or SPECS[name].default(env)) != now.values[name]:
            out.append(p)
    return out


# A made-up reading, and not one of the prompt's examples: a model could repeat those.
SAMPLE = FeedbackInput(
    72, 65, 90, "she sell fresh bread", "She sells fresh bread.", [WordError("sells", "mispronunciation", 41)]
)


def _try_models(
    db: Session, providers: list[str], changes: dict[str, Any], now: Runtime, env: Settings, whole_answer: bool
) -> None:
    """One real call to each new model: the smallest one, or a whole feedback that must obey our voice. Paid by us, so
    counted and limited."""
    providers = [p for p in providers if getattr(env, f"{p}_api_key")]
    if tired := [p for p in providers if not health.claim_model_check(db, p)]:
        raise Refused("too_many_checks", [f"feedback.{p}.model" for p in tired])
    used: dict[str, Any] = {}
    for name, value in changes.items():
        used |= SPECS[name].use(SPECS[name].default(env) if value is None else value)
    settings = now.settings.model_copy(update=used)

    def problem(provider: str) -> str | None:
        client, code = BUILDERS[provider](settings), "model_not_working"
        try:
            if whole_answer:
                answer = client.generate(SAMPLE)
                code, cost = "answer_not_usable", answer.cost_micro_usd
                in_our_voice(SAMPLE, answer)
            else:
                cost = client.ping()
            code = None
        except FeedbackError as exc:
            cost = exc.cost_micro_usd
        uncharged.record(provider, "model_check", cost)
        return code

    if providers:
        with ThreadPoolExecutor(len(providers)) as pool:
            found = dict(zip(providers, pool.map(problem, providers), strict=True))
        for code in ("model_not_working", "answer_not_usable"):
            if broken := [f"feedback.{p}.model" for p in providers if found[p] == code]:
                raise Refused(code, broken)


def change(
    db: Session,
    version: int,
    changes: dict[str, Any],
    changed_by: str,
    env: Settings | None = None,
    whole_answer: bool = False,
) -> Runtime:
    """Save all of `changes` as the version after `version`, or nothing. None removes a change: .env counts again."""
    env = env or get_settings()
    errors = {}
    for name, value in changes.items():
        if name not in SPECS:
            errors[name] = "unknown_setting"
        elif value is not None and (code := SPECS[name].check(value)):
            errors[name] = code
    if errors:
        raise NotValid(errors)
    now = read(db, env)
    if version != now.version:
        raise Refused("stale_version", [])
    after_it = now.values | {n: SPECS[n].default(env) if v is None else v for n, v in changes.items()}
    # Only when this change is about the pause: a pause from .env without a message must not block every other setting.
    about_pause = not changes.keys().isdisjoint({"service.state", "service.message"})
    if about_pause and after_it["service.state"] == "paused" and not after_it["service.message"]:
        raise NotValid({"service.message": "required"})
    new_models = _new_models(changes, now, env)
    # A new model at the old model's prices would show a wrong cost from the first recording on.
    prices = [f"feedback.{p}.{price}" for p in new_models for price in PRICES[p]]
    if forgotten := [n for n in prices if n not in changes]:
        raise NotValid(dict.fromkeys(forgotten, "required"))
    if missing := [n for n, v in changes.items() if v is not None and not SPECS[n].configured(v, env)]:
        raise Refused("provider_not_configured", missing)
    before = now.row.overrides if now.row else {}  # names this version does not know stay as they are
    after = {n: v for n, v in {**before, **changes}.items() if v is not None}
    history = [{"name": n, "before": before.get(n), "after": v} for n, v in changes.items() if before.get(n) != v]
    if not history:
        return now
    _try_models(db, new_models, changes, now, env, whole_answer)
    db.add(SettingVersion(version=now.version + 1, changed_by=changed_by, changes=history, overrides=after))
    try:
        db.commit()
    except IntegrityError:  # someone saved the same version a moment earlier
        db.rollback()
        raise Refused("stale_version", []) from None
    return read(db, env)

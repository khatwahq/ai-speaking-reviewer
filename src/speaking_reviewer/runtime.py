"""Settings that the panel changes while the service runs (docs/RUNTIME_SETTINGS.md).

`.env` holds the defaults. Each change is one row of `setting_versions` with everything the panel has set so far, so the
newest row is the state and the table is the history. Read at the start of every recording and request: no cache.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import SettingVersion

log = logging.getLogger(__name__)
FEEDBACK_PROVIDERS = ("anthropic", "deepseek")


@dataclass(frozen=True)
class Spec:
    """One setting. `check` returns the code of what is wrong with a value, or None."""

    type: str
    default: Callable[[Settings], Any]
    check: Callable[[Any], str | None]
    use: Callable[[Any], dict[str, Any]]  # the fields of Settings it replaces
    configured: Callable[[Any, Settings], bool] = lambda value, s: True
    owner_only: bool = False
    unit: str | None = None
    min: int | None = None
    max: int | None = None
    choices: tuple[str, ...] | None = None


def _chain(s: Settings) -> list[str]:
    names = s.feedback_chain()
    return names[: names.index("template")] if "template" in names else names  # nothing after it is ever called


def _check_chain(value: Any) -> str | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "wrong_type"
    if any(v not in FEEDBACK_PROVIDERS for v in value):
        return "not_a_choice"
    return "repeated" if len(set(value)) < len(value) else None


SPECS: dict[str, Spec] = {
    "feedback.chain": Spec(  # an empty list = only our template
        type="list",
        default=_chain,
        check=_check_chain,
        use=lambda v: {"feedback_providers": ",".join([*v, "template"])},
        configured=lambda v, s: all(getattr(s, f"{name}_api_key") for name in v),
        min=0,
        max=len(FEEDBACK_PROVIDERS),
        choices=FEEDBACK_PROVIDERS,
    ),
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
    values, problems, used = {}, {}, {}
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
            if name not in _last_good:
                values[name] = spec.default(env)
                continue
            value = _last_good[name]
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


def change(db: Session, version: int, changes: dict[str, Any], changed_by: str, env: Settings | None = None) -> Runtime:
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
    if missing := [n for n, v in changes.items() if v is not None and not SPECS[n].configured(v, env)]:
        raise Refused("provider_not_configured", missing)
    before = now.row.overrides if now.row else {}  # names this version does not know stay as they are
    after = {n: v for n, v in {**before, **changes}.items() if v is not None}
    history = [{"name": n, "before": before.get(n), "after": v} for n, v in changes.items() if before.get(n) != v]
    if not history:
        return now
    db.add(SettingVersion(version=now.version + 1, changed_by=changed_by, changes=history, overrides=after))
    try:
        db.commit()
    except IntegrityError:  # someone saved the same version a moment earlier
        db.rollback()
        raise Refused("stale_version", []) from None
    return read(db, env)

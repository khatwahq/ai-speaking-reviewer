"""The settings the panel runs this service with (docs/RUNTIME_SETTINGS.md). No secret is a setting."""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from speaking_reviewer import runtime
from speaking_reviewer.api.deps import require_admin
from speaking_reviewer.api.schemas import ChangedBy
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import SettingVersion

router = APIRouter(prefix="/admin/settings", dependencies=[Depends(require_admin)], tags=["admin"])


class SettingOut(BaseModel):
    value: Any  # in use now
    default: Any  # from .env
    source: Literal["panel", "env"]
    problem: str | None  # why the stored value cannot be used
    owner_only: bool  # for the panel to enforce: this service cannot tell who the person is
    type: str
    unit: str | None
    min: int | None
    max: int | None
    choices: list[str] | None


class SettingsOut(BaseModel):
    version: int  # 0: nothing was ever changed
    changed_at: datetime | None
    changed_by: str | None
    settings: dict[str, SettingOut]


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Annotated[StrictInt, Field(ge=0)]  # the one this change is based on
    changed_by: ChangedBy
    changes: Annotated[dict[str, Any], Field(min_length=1, max_length=100)]
    check_answer: bool = False  # a new model must also write one whole feedback that obeys our voice


class Change(BaseModel):
    name: str
    before: Any  # null: the default from .env
    after: Any


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: int
    changed_at: datetime
    changed_by: str
    changes: list[Change]


class HistoryOut(BaseModel):
    changes: list[VersionOut]


def _out(now: runtime.Runtime) -> SettingsOut:
    env = get_settings()
    return SettingsOut(
        version=now.version,
        changed_at=now.row and now.row.changed_at,
        changed_by=now.row and now.row.changed_by,
        settings={
            name: SettingOut(
                value=now.values[name],
                default=spec.default(env),
                source="panel" if name in now.from_panel else "env",
                problem=now.problems.get(name),
                owner_only=spec.owner_only,
                type=spec.type,
                unit=spec.unit,
                min=spec.min,
                max=spec.max,
                choices=spec.choices and list(spec.choices),
            )
            for name, spec in runtime.SPECS.items()
        },
    )


@router.get("", response_model=SettingsOut)
def get_all(db: Session = Depends(get_session)):
    return _out(runtime.read(db, get_settings()))


@router.patch(
    "",
    response_model=SettingsOut,
    responses={
        409: {"description": "stale_version, provider_not_configured, model_not_working or answer_not_usable"},
        422: {"description": "Not valid"},
        429: {"description": "too_many_checks: 5 new models tried within an hour"},
    },
)
def change(body: SettingsPatch, db: Session = Depends(get_session)):
    if "\x00" in body.changed_by:  # PostgreSQL cannot store it
        return JSONResponse({"errors": {"changed_by": "wrong_type"}}, 422)
    try:
        return _out(
            runtime.change(
                db, body.version, body.changes, body.changed_by, get_settings(), whole_answer=body.check_answer
            )
        )
    except runtime.NotValid as exc:
        errors = {name.encode("utf-8", "replace").decode(): code for name, code in exc.errors.items()}
        return JSONResponse({"errors": errors}, 422)
    except runtime.Refused as exc:
        status = 429 if exc.code == "too_many_checks" else 409
        return JSONResponse({"code": exc.code, "settings": exc.settings}, status)


@router.get("/history", response_model=HistoryOut)
def history(
    before: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    db: Session = Depends(get_session),
):
    rows = select(SettingVersion).order_by(SettingVersion.version.desc()).limit(limit)
    if before is not None:
        rows = rows.where(SettingVersion.version < before)
    return HistoryOut(changes=[VersionOut.model_validate(r) for r in db.scalars(rows)])

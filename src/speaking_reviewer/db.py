from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from speaking_reviewer.config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_factory: sessionmaker[Session] | None = None


def get_engine():
    global _engine, _factory
    if _engine is None:
        _engine = create_engine(get_settings().database_url, pool_pre_ping=True)
        _factory = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def reset_engine() -> None:
    """Drop the cached engine (tests point the service at a different database)."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _factory = None


def get_session() -> Iterator[Session]:
    get_engine()
    if _factory is None:  # pragma: no cover
        raise RuntimeError("engine not initialised")
    with _factory() as session:
        yield session

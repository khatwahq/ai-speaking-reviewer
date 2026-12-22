from alembic import context
from sqlalchemy import create_engine

from speaking_reviewer import models  # noqa: F401  (registers tables)
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import Base

target_metadata = Base.metadata


def run_migrations_online() -> None:
    engine = create_engine(get_settings().database_url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()

from alembic import context
from sqlalchemy import create_engine

from khatwa_ai import models  # noqa: F401  (registers tables)
from khatwa_ai.config import get_settings
from khatwa_ai.db import Base

target_metadata = Base.metadata


def run_migrations_online() -> None:
    engine = create_engine(get_settings().database_url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()

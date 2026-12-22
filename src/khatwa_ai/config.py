from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KHATWA_AI_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://khatwa_ai:khatwa_ai@localhost:5432/khatwa_ai"
    admin_key: str = ""
    key_pepper: str = ""
    # Product defaults (owner decisions 22 Dec 2026): 20,000 minutes pool, 20 minutes per student.
    default_pool_seconds: int = 20_000 * 60
    default_student_seconds: int = 20 * 60


@lru_cache
def get_settings() -> Settings:
    return Settings()

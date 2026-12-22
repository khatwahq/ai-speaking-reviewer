from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AISR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://speaking_reviewer:speaking_reviewer@localhost:5432/speaking_reviewer"
    admin_key: str = ""
    key_pepper: str = ""
    audio_dir: str = "./data/audio"
    max_upload_bytes: int = 2 * 1024 * 1024  # 30 s of 16 kHz mono PCM16 is about 1 MB
    provider: str = "azure"  # 'azure' | 'stub'
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    # Product defaults (owner decisions 22 Dec 2026): 20,000 minutes pool, 20 minutes per student.
    default_pool_seconds: int = 20_000 * 60
    default_student_seconds: int = 20 * 60


@lru_cache
def get_settings() -> Settings:
    return Settings()

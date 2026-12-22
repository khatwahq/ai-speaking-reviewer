from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AISR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://speaking_reviewer:speaking_reviewer@localhost:5432/speaking_reviewer"
    admin_key: str = ""
    key_pepper: str = ""
    # Product defaults (owner decisions 22 Dec 2026): 20,000 minutes pool, 20 minutes per student.
    default_pool_seconds: int = 20_000 * 60
    default_student_seconds: int = 20 * 60
    # Student feedback (DeepSeek). Empty key = template-only feedback.
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    # Micro-USD per 1M tokens, deepseek-flash PEAK rates ($0.006 / $0.30 / $1.20), so cost is never understated.
    # Off-peak is half. Source: https://api-docs.deepseek.com/quick_start/pricing (checked 22 Dec 2026).
    deepseek_price_cache_hit_micro_usd: int = 6_000
    deepseek_price_cache_miss_micro_usd: int = 300_000
    deepseek_price_output_micro_usd: int = 1_200_000


@lru_cache
def get_settings() -> Settings:
    return Settings()

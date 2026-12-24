from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AISR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://speaking_reviewer:speaking_reviewer@localhost:5432/speaking_reviewer"
    admin_key: str = ""
    key_pepper: str = ""
    heartbeat_file: str = "/tmp/worker-heartbeat"  # noqa: S108  (the worker touches it; the container healthcheck reads it)
    audio_dir: str = "./data/audio"
    max_upload_bytes: int = 2 * 1024 * 1024  # 30 s of 16 kHz mono PCM16 is about 1 MB
    provider: str = "azure"  # 'azure' | 'stub'
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    # Product defaults (owner decisions 22 Dec 2026): 20,000 minutes pool, 20 minutes per student.
    default_pool_seconds: int = 20_000 * 60
    default_student_seconds: int = 20 * 60
    # Student feedback: providers tried in this order; the first to answer wins, an error or timeout falls through to
    # the next, and "template" (no network, always works) ends every chain. A provider without a key is skipped.
    feedback_providers: str = "anthropic,deepseek,template"
    # Anthropic (Claude Haiku 5.5). Micro-USD per 1M tokens: $0.10 input, $0.50 output, $0.01 cache read, cache
    # write 1.25x input. Prompts under 100k tokens. Source: platform.claude.com/docs/en/about-claude/pricing (24 Dec).
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_price_input_micro_usd: int = 100_000
    anthropic_price_output_micro_usd: int = 500_000
    anthropic_price_cache_read_micro_usd: int = 10_000
    anthropic_price_cache_write_micro_usd: int = 125_000
    # DeepSeek. Empty key = skipped.
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    # Micro-USD per 1M tokens, deepseek-flash PEAK rates ($0.006 / $0.30 / $1.20), so cost is never understated.
    # Off-peak is half. Source: https://api-docs.deepseek.com/quick_start/pricing (checked 22 Dec 2026).
    deepseek_price_cache_hit_micro_usd: int = 6_000
    deepseek_price_cache_miss_micro_usd: int = 300_000
    deepseek_price_output_micro_usd: int = 1_200_000

    def feedback_chain(self) -> list[str]:
        """The configured provider names in order. An unknown name stops the service at startup (a typo must not
        silently turn the AI off)."""
        names = [n.strip().lower() for n in self.feedback_providers.split(",") if n.strip()]
        unknown = [n for n in names if n not in ("anthropic", "deepseek", "template")]
        if unknown:
            raise RuntimeError("AISR_FEEDBACK_PROVIDERS: unknown provider " + ", ".join(unknown))
        return names

    def require_secrets(self) -> None:
        """Fail fast at startup: without these the service cannot authenticate anyone (names only, never values)."""
        missing = [
            name
            for name, value in (("AISR_ADMIN_KEY", self.admin_key), ("AISR_KEY_PEPPER", self.key_pepper))
            if not value
        ]
        if missing:
            raise RuntimeError("missing required settings: " + ", ".join(missing))
        # An .env line like `AISR_ADMIN_KEY=   # comment` makes Docker Compose use the comment as the value: a key that
        # anyone who has read the template knows.
        keys = ("admin_key", "key_pepper", "azure_speech_key", "anthropic_api_key", "deepseek_api_key")
        comments = ["AISR_" + name.upper() for name in keys if getattr(self, name).lstrip().startswith("#")]
        if comments:
            raise RuntimeError("these settings hold a comment instead of a value: " + ", ".join(comments))
        self.feedback_chain()


@lru_cache
def get_settings() -> Settings:
    return Settings()

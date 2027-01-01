import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Azure's Speech service and nothing else of azure.com: anyone can register a name under cloudapp.azure.com.
SPEECH_ADDRESS = (
    r"https://[a-z0-9-]+\.(?:stt\.speech\.microsoft\.com|api\.cognitive\.microsoft\.com|cognitiveservices\.azure\.com)"
    r"/[A-Za-z0-9/._-]*"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AISR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://speaking_reviewer:speaking_reviewer@localhost:5432/speaking_reviewer"
    admin_key: str = ""
    key_pepper: str = ""
    heartbeat_file: str = "/tmp/worker-heartbeat"  # noqa: S108  (the worker touches it; the container healthcheck reads it)
    audio_dir: str = "./data/audio"
    max_upload_bytes: int = 2 * 1024 * 1024  # 30 s of 16 kHz mono PCM16 is about 1 MB
    # paused: recordings are accepted and wait, none is marked or paid. Normally changed on the panel (runtime.py).
    service_state: Literal["on", "paused"] = "on"
    service_message: str = ""  # what students read meanwhile
    service_concurrency: int = 20  # marked at the same time, over all workers; above their number it does nothing
    feedback_max_characters: int = 480  # the longest text a student reads (feedback/voice.py)
    feedback_explained_words: int = 10  # wrong words that get their own note from the AI; the others get ours
    # A silence this long is a pause, and a long one (rhythm.py). First guesses: check them with real recordings.
    rhythm_short_ms: int = Field(default=200, gt=0)
    rhythm_long_ms: int = Field(default=400, gt=0)
    # How much of the fluency score the pauses make up, in percent, when a teacher counts them.
    rhythm_fluency_percent: int = Field(default=50, ge=0, le=100)
    provider: str = "azure"  # 'azure' | 'stub'
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    # For a fault that must not wait for new code: the whole address of the recognition call, and how long to wait.
    # At the limits a recording stays under the worker's 120 s healthcheck: 30 (free tier's line) + 40 + 2 x 2 x 12.
    # With a third feedback provider each try gets at most 8 s (build_chain), so the sum stays the same.
    azure_speech_endpoint: str = ""
    azure_timeout_seconds: float = Field(default=30, ge=5, le=40)
    feedback_timeout_seconds: float = Field(default=8, ge=3, le=12)  # each try, whichever provider writes
    # S0 = the paid key only. F0 = the free key only: recordings wait at the guard. auto = free until the guard, then
    # paid. The free resource must be in the same region.
    azure_speech_tier: Literal["S0", "F0", "auto"] = "S0"
    azure_speech_key_free: str = ""
    azure_free_cap_minutes: int = 300  # Microsoft's monthly allowance (5 hours)
    azure_free_guard_minutes: int = Field(default=280, gt=0)  # where we stop
    # Our cost estimate for one hour of audio, in micro-USD: speech-to-text, and what prosody adds (azure.py).
    azure_price_per_hour_micro_usd: int = 1_000_000
    azure_prosody_extra_per_hour_micro_usd: int = 300_000
    # Product defaults (owner decisions 22 Dec 2026): 20,000 minutes pool, 20 minutes per student.
    default_pool_seconds: int = 20_000 * 60
    default_student_seconds: int = 20 * 60
    # Student feedback: providers tried in this order; the first to answer wins, an error or timeout falls through to
    # the next, and "template" (no network, always works) ends every chain. A provider without a key is skipped.
    feedback_providers: str = "anthropic,deepseek,template"
    # Anthropic (Claude Haiku 5.5). Micro-USD per 1M tokens: $0.10 input, $0.50 output, $0.01 cache read, cache
    # write 1.25x input. Prompts under 100k tokens. Source: platform.claude.com/docs/en/about-claude/pricing (24 Dec).
    anthropic_api_key: str = ""
    # Optional: an Admin key, to read Anthropic's own cost report once a day (balances.py). It can manage the whole
    # organization, so leave it empty unless the owner wants that check.
    anthropic_admin_key: str = ""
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
    # OpenAI. Used only when its key is set and "openai" is in the feedback order. Micro-USD per 1M tokens: $0.10
    # input, $0.50 output, $0.01 cached, $0.125 cache write. Source: developers.openai.com/api/docs/pricing (25 Dec).
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-6-luna"
    openai_price_input_micro_usd: int = 100_000
    openai_price_output_micro_usd: int = 500_000
    openai_price_cache_read_micro_usd: int = 10_000
    openai_price_cache_write_micro_usd: int = 125_000

    settings_version: int = 0  # set by runtime.py, never by .env: the version of the panel's changes on top of it

    @field_validator("azure_speech_endpoint")
    @classmethod
    def _microsofts(cls, value: str) -> str:
        """The key goes to this address, so a typing error must not send it to a stranger."""
        if value and not re.fullmatch(SPEECH_ADDRESS, value):
            raise ValueError("must be an https:// address of Azure's Speech service")
        return value

    def feedback_chain(self) -> list[str]:
        """The configured provider names in order. An unknown name stops the service at startup (a typo must not
        silently turn the AI off)."""
        names = [n.strip().lower() for n in self.feedback_providers.split(",") if n.strip()]
        unknown = [n for n in names if n not in ("anthropic", "deepseek", "openai", "template")]
        if unknown:
            raise RuntimeError("AISR_FEEDBACK_PROVIDERS: unknown provider " + ", ".join(unknown))
        return names

    def ai_chain(self) -> list[str]:
        """The providers that can be called: nothing after "template" ever is."""
        names = self.feedback_chain()
        return names[: names.index("template")] if "template" in names else names

    @property
    def uses_openai(self) -> bool:
        """Ask it of runtime.read(): the panel's order counts, not only .env."""
        return bool(self.openai_api_key) or "openai" in self.ai_chain()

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
        keys = (
            "admin_key",
            "key_pepper",
            "azure_speech_key",
            "azure_speech_key_free",
            "anthropic_api_key",
            "anthropic_admin_key",
            "deepseek_api_key",
            "openai_api_key",
        )
        comments = ["AISR_" + name.upper() for name in keys if getattr(self, name).lstrip().startswith("#")]
        if comments:
            raise RuntimeError("these settings hold a comment instead of a value: " + ", ".join(comments))
        if self.azure_free_guard_minutes > self.azure_free_cap_minutes:
            raise RuntimeError("AISR_AZURE_FREE_GUARD_MINUTES is above AISR_AZURE_FREE_CAP_MINUTES")
        self.feedback_chain()


@lru_cache
def get_settings() -> Settings:
    return Settings()

"""Environment-backed settings, read once. No other module reads os.environ."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Pinned upstream base URLs. Deliberately not configurable: the gateway must never
# call a host derived from request content.
OPENAI_BASE_URL = "https://api.openai.com/v1"
ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_API_VERSION = "2023-06-01"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    database_url: str = "sqlite:///data/gateway.db"

    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    gemini_api_key: str | None = None

    redis_url: str | None = None

    lgw_embedding_provider: str | None = None
    lgw_embedding_model: str | None = None

    # Bounded so a typo fails at startup instead of on every request: a zero timeout fails
    # every upstream call, a zero output cap is refused by every provider, and a similarity
    # threshold of 0 or below would serve a cached answer to an unrelated question.
    lgw_connect_timeout_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    lgw_upstream_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)

    lgw_default_max_output_tokens: int = Field(default=1024, ge=1)
    lgw_reservation_ttl_seconds: int = Field(default=900, ge=1)

    lgw_cache_similarity_threshold: float = Field(default=0.93, gt=0, le=1, allow_inf_nan=False)
    lgw_cache_ttl_hours: int = Field(default=24, ge=0)
    lgw_cache_scan_limit: int = Field(default=512, ge=0)
    lgw_cache_max_entries_per_key: int = Field(default=2000, ge=0)

    lgw_max_body_kb: int = Field(default=256, ge=1)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


PROVIDER_KEY_FIELDS = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "gemini": "gemini_api_key",
}


def provider_api_key(provider: str) -> str | None:
    """The configured credential for a provider, or None when it is absent or unknown."""
    field = PROVIDER_KEY_FIELDS.get(provider)
    if field is None:
        return None
    return getattr(get_settings(), field)

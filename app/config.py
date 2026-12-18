from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


LEADERSHIP_KEYWORDS: tuple[str, ...] = (
    "руководитель",
    "директор",
    "начальник",
    "управляющий",
    "глава",
    "тимлид",
    "тим лид",
    "лид",
    "техлид",
    "cto",
    "ceo",
    "cfo",
    "coo",
    "cmo",
    "cpo",
    "cio",
    "vp",
    "vice president",
    "head",
    "director",
    "chief",
    "team lead",
    "tech lead",
    "lead",
    "manager",
    "owner",
    "founder",
    "co-founder",
    "основатель",
    "сооснователь",
)

LEADERSHIP_STOP_WORDS: tuple[str, ...] = (
    "assistant",
    "помощник",
    "ассистент",
    "intern",
    "стажер",
    "стажёр",
    "junior",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    service_api_key: SecretStr
    harvest_api_key: SecretStr
    redis_url: str = "redis://localhost:6379/0"
    harvest_base_url: str = "https://api.harvestapi.io"
    cache_ttl_seconds: int = 1_209_600
    harvest_max_concurrency: int = 5
    harvest_max_retries: int = 3
    retry_base_delay_seconds: float = 0.5
    retry_max_delay_seconds: float = 8.0
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 25.0
    write_timeout_seconds: float = 10.0
    pool_timeout_seconds: float = 5.0
    redis_socket_timeout_seconds: float = 2.0
    lead_max_pages: int = 5
    rate_limit_per_minute: int = 60
    job_ttl_seconds: int = 86_400
    rf_cis_only: bool = True
    default_limit: int = 5

    @field_validator("service_api_key", "harvest_api_key")
    @classmethod
    def validate_required_secrets(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("API keys must not be empty")
        return value

    @field_validator("cache_ttl_seconds")
    @classmethod
    def validate_cache_ttl(cls, value: int) -> int:
        if value < 1:
            raise ValueError("CACHE_TTL_SECONDS must be greater than zero")
        return value

    @field_validator("harvest_max_concurrency")
    @classmethod
    def validate_harvest_concurrency(cls, value: int) -> int:
        if not 1 <= value <= 40:
            raise ValueError("HARVEST_MAX_CONCURRENCY must be between 1 and 40")
        return value

    @field_validator("default_limit")
    @classmethod
    def validate_default_limit(cls, value: int) -> int:
        if not 1 <= value <= 50:
            raise ValueError("DEFAULT_LIMIT must be between 1 and 50")
        return value

    @field_validator("lead_max_pages")
    @classmethod
    def validate_lead_pages(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("LEAD_MAX_PAGES must be between 1 and 100")
        return value

    @field_validator("rate_limit_per_minute")
    @classmethod
    def validate_rate_limit(cls, value: int) -> int:
        if value < 0:
            raise ValueError("RATE_LIMIT_PER_MINUTE must be zero (disabled) or positive")
        return value

    @field_validator("harvest_max_retries")
    @classmethod
    def validate_harvest_retries(cls, value: int) -> int:
        if not 0 <= value <= 10:
            raise ValueError("HARVEST_MAX_RETRIES must be between 0 and 10")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

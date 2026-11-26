"""Application configuration powered by pydantic-settings."""

from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """Normalize postgres:// and postgresql:// URLs to SQLAlchemy psycopg3 driver URLs."""
    cleaned = (url or "").strip()
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    return cleaned


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str = "postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote"
    default_tenant_id: str = "demo-ontario-brokerage"

    mock_llm: bool = True
    llm_provider: str = "openai"  # "openai" | "gemini"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    twilio_auth_token: str = ""
    verify_twilio_signature: bool = Field(
        default=False,
        validation_alias=AliasChoices("VERIFY_TWILIO_SIGNATURE", "TWILIO_VERIFY_SIGNATURE"),
    )
    public_base_url: str = ""

    phone_hash_salt: str = "relayquote-dev-salt-change-me"
    eval_llm_judge: bool = False

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_db_url(cls, value: str) -> str:
        return normalize_database_url(str(value))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def clear_settings_cache() -> None:
    get_settings.cache_clear()

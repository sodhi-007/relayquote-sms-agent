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
    default_tenant_id: str = "angad-ai-services"

    public_base_url: str = ""
    background_url: str = "https://angadai.example.com/about"

    mock_llm: bool = True
    llm_provider: str = "openai"  # "openai" | "azure_openai" | "gemini"
    openai_api_key: str = ""
    # With LLM_PROVIDER=azure_openai, OPENAI_MODEL / PROPOSAL_MODEL / PROPOSAL_CRITIC_MODEL are the
    # names of your Azure deployments.
    openai_model: str = "gpt-4o-mini"
    azure_openai_endpoint: str = ""  # https://<resource>.openai.azure.com
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = "2024-10-21"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    # On by default: with no TWILIO_AUTH_TOKEN every Twilio request is then rejected, so an unused
    # Twilio webhook can never be used to inject fake messages. Set false only for local testing.
    verify_twilio_signature: bool = Field(
        default=True,
        validation_alias=AliasChoices("VERIFY_TWILIO_SIGNATURE", "TWILIO_VERIFY_SIGNATURE"),
    )

    # Meta WhatsApp Cloud API (free test number; replies allowed in the 24h service window)
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_graph_api_version: str = "v27.0"
    whatsapp_display_number: str = ""  # optional, e.g. +15551234567, powers the wa.me chat link

    phone_hash_salt: str = "angad-ai-dev-salt-change-me"
    phone_encryption_key: str = ""
    eval_llm_judge: bool = False

    # Proposal agent
    portfolio_url: str = ""
    proposal_deadline_min: int = 25  # fall back to Angad if no proposal is out by then
    # Model that writes proposals (a stronger model than the chat one is recommended).
    # Empty = use OPENAI_MODEL / GEMINI_MODEL. PROPOSAL_CRITIC_MODEL defaults to the chat model.
    proposal_model: str = ""
    proposal_critic_model: str = ""
    proposal_llm_timeout_seconds: float = 120.0

    # Endpoint protection. JOBS_API_KEY guards /jobs/*; DEV_API_KEY guards /dev/simulate
    # whenever DEMO_CHAT_ENABLED=false (the public /chat demo page calls /dev/simulate).
    jobs_api_key: str = ""
    dev_api_key: str = ""
    demo_chat_enabled: bool = True
    # Public web chat: limits that protect the AI credit (0 = off) and the developer view
    # (workflow step, consent, sample-details button) that clients should not see.
    chat_messages_per_10min: int = 20
    chat_new_chats_per_day: int = 30
    chat_debug: bool = False

    # Background job worker (thread started with the app)
    worker_enabled: bool = True
    worker_poll_seconds: float = 5.0

    # Follow-ups for clients who go quiet (counted from when it became their turn to reply)
    followup_first_hours: float = 48.0
    followup_second_hours: float = 120.0
    archive_after_hours: float = 336.0  # 14 days: archived with no message
    followup_sweep_minutes: float = 60.0  # how often the worker checks; 0 = only POST /jobs/followups
    # WhatsApp only allows free text within 24 h of the client's last message. Later reminders need
    # an approved utility template with one body variable ({{1}} = the reminder text).
    whatsapp_reminder_template: str = ""
    whatsapp_template_language: str = "en"

    # Read-only /admin/proposals (HTTP Basic auth, any user name, this as the password). Off when empty.
    admin_api_key: str = ""

    # Email notifications to Angad (handoffs, failovers, acceptances). Disabled until set.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    owner_email: str = ""

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_db_url(cls, value: str) -> str:
        return normalize_database_url(str(value))

    @property
    def effective_public_base_url(self) -> str:
        base = (self.public_base_url or "").strip().rstrip("/")
        return base or "http://localhost:8000"

    @property
    def proactive_sms_enabled(self) -> bool:
        return bool(
            self.verify_twilio_signature
            and self.twilio_account_sid.strip()
            and self.twilio_auth_token.strip()
        )

    @property
    def email_enabled(self) -> bool:
        return bool(self.smtp_host.strip() and self.owner_email.strip())

    @property
    def whatsapp_cloud_enabled(self) -> bool:
        return all(
            value.strip()
            for value in (
                self.whatsapp_access_token,
                self.whatsapp_phone_number_id,
                self.whatsapp_verify_token,
                self.whatsapp_app_secret,
            )
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def clear_settings_cache() -> None:
    get_settings.cache_clear()

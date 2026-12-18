"""Shared test settings."""

from __future__ import annotations

import pytest

from app.chat_limits import reset_chat_limits
from app.config import Settings, clear_settings_cache

# Tests never read the developer's local .env (real keys, local database, admin password):
# they run on code defaults plus what each test sets.
Settings.model_config["env_file"] = None


@pytest.fixture(autouse=True)
def _no_background_worker(monkeypatch: pytest.MonkeyPatch):
    """Tests run due jobs explicitly with run_pending_jobs(); no thread races the assertions."""
    monkeypatch.setenv("WORKER_ENABLED", "false")
    # Tests send many chat messages from one address; the limits have their own tests.
    monkeypatch.setenv("CHAT_MESSAGES_PER_10MIN", "0")
    monkeypatch.setenv("CHAT_NEW_CHATS_PER_DAY", "0")
    reset_chat_limits()
    for key in (
        "SMTP_HOST", "OWNER_EMAIL", "JOBS_API_KEY", "DEV_API_KEY", "DEMO_CHAT_ENABLED",
        "ADMIN_API_KEY", "WHATSAPP_REMINDER_TEMPLATE", "CHAT_DEBUG",
    ):
        monkeypatch.delenv(key, raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()

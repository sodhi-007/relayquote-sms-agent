"""Shared test settings."""

from __future__ import annotations

import pytest

from app.config import clear_settings_cache


@pytest.fixture(autouse=True)
def _no_background_worker(monkeypatch: pytest.MonkeyPatch):
    """Tests run due jobs explicitly with run_pending_jobs(); no thread races the assertions."""
    monkeypatch.setenv("WORKER_ENABLED", "false")
    for key in (
        "SMTP_HOST", "OWNER_EMAIL", "JOBS_API_KEY", "DEV_API_KEY", "DEMO_CHAT_ENABLED",
        "ADMIN_API_KEY", "WHATSAPP_REMINDER_TEMPLATE",
    ):
        monkeypatch.delenv(key, raising=False)
    clear_settings_cache()
    yield
    clear_settings_cache()

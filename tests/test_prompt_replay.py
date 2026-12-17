"""DONE replays the latest prompt without changing state, whether or not the proactive send worked."""

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Conversation, Message, get_session_factory
from test_pipeline import _INTAKE_PAYLOAD, _intake_path, _signed_webhook, test_client, twilio_rest


@pytest.mark.parametrize("queued", [True, False])
def test_done_replays_current_prompt_without_advancing(
    test_client: TestClient, twilio_rest: MagicMock, queued: bool
) -> None:
    if not queued:
        twilio_rest.create.side_effect = RuntimeError("Test provider rejected the request")

    def text(body: str) -> str:
        return _signed_webhook(
            test_client, "+14165550140", "+14165550141", body, f"SM{uuid.uuid4().hex}"
        )

    greeting = text("Hello")
    assert text("DONE") == greeting  # nothing submitted yet: the greeting is the current prompt

    partial = {k: v for k, v in _INTAKE_PAYLOAD.items()}
    form = test_client.post(_intake_path(greeting), json=partial)
    assert form.status_code == 200
    assert form.json()["proactive_sms_sent"] is queued
    confirmation = form.json()["reply_preview"]
    assert "within 30 minutes" in confirmation

    assert text("DONE") == confirmation
    assert text("Done") == confirmation
    with get_session_factory()() as db:
        conversation = db.scalars(select(Conversation)).one()
        assert conversation.workflow_step == "DRAFTING"
        assert "intake_notes" not in conversation.collected_fields  # replays aren't notes
        replays = db.scalars(select(Message).where(Message.direction == "INBOUND", Message.body.in_(["DONE", "Done"])))
        assert all(not message.llm_called for message in replays)

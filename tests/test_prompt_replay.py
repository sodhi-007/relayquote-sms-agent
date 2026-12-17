import re
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Conversation, Message, get_session_factory
from test_pipeline import _INDIVIDUAL_PAYLOAD, _signed_webhook, test_client, twilio_rest


@pytest.mark.parametrize("track", ["individual", "org"])
@pytest.mark.parametrize("queued", [True, False])
def test_done_replays_current_prompt_without_advancing(
    test_client: TestClient, twilio_rest: MagicMock, track: str, queued: bool
) -> None:
    if not queued:
        twilio_rest.create.side_effect = RuntimeError("Test provider rejected the request")

    def text(body: str) -> str:
        return _signed_webhook(
            test_client, "+14165550140", "+14165550141", body, f"SM{uuid.uuid4().hex}"
        )

    text("Hello")
    link_reply = text("3 users" if track == "individual" else "50 users")
    form_path = re.search(r"/req/[\w-]+/[\w-]+", link_reply).group()
    org_payload = {
        "company_name": "Test Company",
        "industry": "Retail",
        "workflow_notes": "Support inquiries",
        "existing_tech_stack": "Gmail",
    }
    form = test_client.post(form_path, data=_INDIVIDUAL_PAYLOAD if track == "individual" else org_payload)
    assert form.status_code == 200
    assert "DONE" in form.text
    assert ("queued for delivery" in form.text) == queued
    original_prompt = twilio_rest.create.call_args.kwargs["body"]

    assert text("DONE") == original_prompt
    assert text("Done") == original_prompt
    if track == "org":
        sizing_prompt = text("ALL")
        assert sizing_prompt != original_prompt
        assert text("DONE") == sizing_prompt

    next_question = text("About 3000 messages a month.")
    assert "hosting" in next_question.lower()
    assert text("DONE") == next_question
    assert text("DONE") == next_question
    with get_session_factory()() as db:
        conversation = db.scalars(select(Conversation)).one()
        assert conversation.workflow_step == "CLARIFYING"
        assert conversation.collected_fields["clarifying_turns"] == 1
        assert conversation.collected_fields["clarifying_answers"] == ["About 3000 messages a month."]
        replays = db.scalars(select(Message).where(Message.direction == "INBOUND", Message.body == "DONE"))
        assert all(not message.llm_called for message in replays)
    assert "/quote/" in text("Cloud hosting, 30 days.")

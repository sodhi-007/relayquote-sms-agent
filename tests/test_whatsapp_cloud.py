"""Meta WhatsApp Cloud API channel: handshake, signatures, payload parsing, replies and follow-ups."""

import hashlib
import hmac
import json
import re
import uuid
from typing import Optional
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import clear_settings_cache
from app.db import Conversation, Message, get_session_factory
from app.rules import decrypt_phone
from app.whatsapp_cloud import META_ROUTE_PREFIX
from test_pipeline import _INDIVIDUAL_PAYLOAD, test_client

APP_SECRET = "test-meta-app-secret"
VERIFY_TOKEN = "test-meta-verify-token"
PHONE_NUMBER_ID = "106540352242922"
USER_DIGITS = "14165550188"
USER_E164 = "+14165550188"


@pytest.fixture()
def graph(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Configure the channel and capture Graph API sends instead of calling Meta."""
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAtest-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", PHONE_NUMBER_ID)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    clear_settings_cache()

    def _accepted(url: str, **_: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"messaging_product": "whatsapp", "messages": [{"id": f"wamid.OUT{uuid.uuid4().hex}"}]},
            request=httpx.Request("POST", url),
        )

    http = MagicMock()
    http.post.side_effect = _accepted
    monkeypatch.setattr("app.whatsapp_cloud.get_http_client", lambda: http)
    return http.post


def _payload(
    body: Optional[str] = None,
    *,
    phone: Optional[str] = USER_DIGITS,
    bsuid: Optional[str] = None,
    wamid: Optional[str] = None,
    kind: str = "text",
    number_id: str = PHONE_NUMBER_ID,
) -> dict:
    message: dict = {"id": wamid or f"wamid.IN{uuid.uuid4().hex}", "timestamp": "1764540000", "type": kind}
    if phone:
        message["from"] = phone
    if bsuid:
        message["from_user_id"] = bsuid
    if kind == "text":
        message["text"] = {"body": body}
    elif kind == "interactive":
        message["interactive"] = {"type": "button_reply", "button_reply": {"id": "b1", "title": body}}
    else:
        message[kind] = {"id": "media-1", "mime_type": "image/jpeg"}
    contact = {"profile": {"name": "Test User"}}
    if phone:
        contact["wa_id"] = phone
    if bsuid:
        contact["user_id"] = bsuid
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15551234567", "phone_number_id": number_id},
        "contacts": [contact],
        "messages": [message],
    }
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA-1", "changes": [{"field": "messages", "value": value}]}],
    }


def _status_payload() -> dict:
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15551234567", "phone_number_id": PHONE_NUMBER_ID},
        "statuses": [{"id": "wamid.X", "status": "delivered", "timestamp": "1", "recipient_id": USER_DIGITS}],
    }
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA-1", "changes": [{"field": "messages", "value": value}]}],
    }


def _deliver(client: TestClient, payload: dict, secret: str = APP_SECRET) -> httpx.Response:
    raw = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/whatsapp",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature},
    )


def _sent(graph: MagicMock) -> list[dict]:
    return [call.kwargs["json"] for call in graph.call_args_list]


def test_verification_handshake(test_client: TestClient, graph: MagicMock) -> None:
    ok = test_client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1158201444"},
    )
    assert ok.status_code == 200
    assert ok.text == "1158201444"

    for params in (
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
    ):
        assert test_client.get("/webhooks/whatsapp", params=params).status_code == 403


def test_unconfigured_channel_returns_503_and_hides_chat_link(test_client: TestClient) -> None:
    assert _deliver(test_client, _payload("Hello")).status_code == 503
    assert "wa.me" not in test_client.get("/chat").text


def test_chat_page_links_to_whatsapp_when_number_configured(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHATSAPP_DISPLAY_NUMBER", "+1 (555) 123-4567")
    clear_settings_cache()
    assert "https://wa.me/15551234567?text=Hello" in test_client.get("/chat").text


def test_bad_signature_never_reaches_engine(test_client: TestClient, graph: MagicMock) -> None:
    resp = _deliver(test_client, _payload("Hello"), secret="not-the-app-secret")
    assert resp.status_code == 403
    graph.assert_not_called()
    with get_session_factory()() as db:
        assert db.scalar(select(Message).limit(1)) is None


def test_text_message_gets_reply_and_retries_are_deduplicated(
    test_client: TestClient, graph: MagicMock
) -> None:
    payload = _payload("Hello")
    assert _deliver(test_client, payload).status_code == 200
    assert _deliver(test_client, payload).status_code == 200  # Meta retry of the same wamid

    assert graph.call_count == 1
    call = graph.call_args
    assert call.args[0] == f"https://graph.facebook.com/v27.0/{PHONE_NUMBER_ID}/messages"
    assert call.kwargs["headers"]["Authorization"] == "Bearer EAAtest-token"
    sent = call.kwargs["json"]
    assert sent["messaging_product"] == "whatsapp"
    assert sent["to"] == USER_E164
    assert "recipient" not in sent
    assert "Angad AI Services" in sent["text"]["body"]
    assert sent["text"]["preview_url"] is True  # welcome message carries the background URL


def test_status_callbacks_foreign_numbers_and_media_are_ignored(
    test_client: TestClient, graph: MagicMock
) -> None:
    assert _deliver(test_client, _status_payload()).status_code == 200
    assert _deliver(test_client, _payload("Hello", number_id="999")).status_code == 200
    assert _deliver(test_client, _payload(kind="image")).status_code == 200
    graph.assert_not_called()


def test_button_taps_are_read_as_text(test_client: TestClient, graph: MagicMock) -> None:
    assert _deliver(test_client, _payload("Hello", kind="interactive")).status_code == 200
    assert "Angad AI Services" in _sent(graph)[0]["text"]["body"]


def test_username_only_user_is_answered_by_bsuid(test_client: TestClient, graph: MagicMock) -> None:
    bsuid = "US.13491208655302741918"
    assert _deliver(test_client, _payload("Hello", phone=None, bsuid=bsuid)).status_code == 200
    sent = _sent(graph)[0]
    assert sent["recipient"] == bsuid
    assert "to" not in sent
    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert conversation.phone_masked == "wa-user"
        assert decrypt_phone(conversation.phone_encrypted) == f"{META_ROUTE_PREFIX}{bsuid}"


def test_stop_is_confirmed_then_conversation_goes_silent(
    test_client: TestClient, graph: MagicMock
) -> None:
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload("STOP"))
    _deliver(test_client, _payload("Are you there?"))
    bodies = [m["text"]["body"] for m in _sent(graph)]
    assert len(bodies) == 2
    assert "unsubscribed" in bodies[1]


def test_form_followup_is_pushed_over_whatsapp(test_client: TestClient, graph: MagicMock) -> None:
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload("3 users"))
    link_reply = _sent(graph)[-1]["text"]["body"]
    form_path = re.search(r"/req/individual/[\w-]+", link_reply).group()

    submitted = test_client.post(form_path, json=_INDIVIDUAL_PAYLOAD)
    assert submitted.status_code == 200
    assert submitted.json()["proactive_sms_sent"] is True
    followup = _sent(graph)[-1]
    assert followup["to"] == USER_E164
    assert followup["text"]["body"] == submitted.json()["next_sms_preview"]

    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert decrypt_phone(conversation.phone_encrypted) == f"{META_ROUTE_PREFIX}{USER_E164}"
        assert conversation.twilio_from_encrypted is None


def test_rejected_send_keeps_webhook_healthy_and_falls_back_to_done(
    test_client: TestClient, graph: MagicMock
) -> None:
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload("3 users"))
    form_path = re.search(r"/req/individual/[\w-]+", _sent(graph)[-1]["text"]["body"]).group()

    graph.side_effect = lambda url, **_: httpx.Response(
        400,
        json={"error": {"code": 131030, "message": "Recipient phone number not in allowed list"}},
        request=httpx.Request("POST", url),
    )
    submitted = test_client.post(form_path, json=_INDIVIDUAL_PAYLOAD)
    assert submitted.json()["proactive_sms_sent"] is False
    assert "DONE" in submitted.json()["reply_instructions"]

    graph.side_effect = None
    graph.return_value = httpx.Response(
        200, json={"messages": [{"id": "wamid.OUT-replay"}]}, request=httpx.Request("POST", "https://x")
    )
    assert _deliver(test_client, _payload("DONE")).status_code == 200
    assert _sent(graph)[-1]["text"]["body"] == submitted.json()["next_sms_preview"]

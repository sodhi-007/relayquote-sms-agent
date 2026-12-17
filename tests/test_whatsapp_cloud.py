"""Meta WhatsApp Cloud API channel: handshake, signatures, payload parsing, replies and follow-ups."""

import hashlib
import hmac
import json
import uuid
from typing import Optional
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import clear_settings_cache
from app.db import Conversation, Handoff, IntakeDocument, Job, Message, Proposal, get_session_factory
from app.ingest import send_proactive_sms
from app.rules import decrypt_phone
from app.whatsapp_cloud import META_ROUTE_PREFIX
from app.worker import run_pending_jobs
from test_pipeline import _INTAKE_PAYLOAD, _intake_path, test_client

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
    mime_type: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    filename: str = "intake.xlsx",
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
    elif kind == "document":
        message["document"] = {"id": "media-doc-1", "mime_type": mime_type, "filename": filename}
        if body:
            message["document"]["caption"] = body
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
    assert sent["text"]["preview_url"] is True  # the greeting carries the form and template links


def test_status_callbacks_foreign_numbers_and_stickers_are_ignored(
    test_client: TestClient, graph: MagicMock
) -> None:
    assert _deliver(test_client, _status_payload()).status_code == 200
    assert _deliver(test_client, _payload("Hello", number_id="999")).status_code == 200
    assert _deliver(test_client, _payload(kind="sticker")).status_code == 200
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
    form_path = _intake_path(_sent(graph)[-1]["text"]["body"])

    submitted = test_client.post(form_path, json=_INTAKE_PAYLOAD)
    assert submitted.status_code == 200
    assert submitted.json()["proactive_sms_sent"] is True
    followup = _sent(graph)[-1]
    assert followup["to"] == USER_E164
    assert followup["text"]["body"] == submitted.json()["reply_preview"]

    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert decrypt_phone(conversation.phone_encrypted) == f"{META_ROUTE_PREFIX}{USER_E164}"
        assert conversation.twilio_from_encrypted is None


def test_rejected_send_keeps_webhook_healthy_and_falls_back_to_done(
    test_client: TestClient, graph: MagicMock
) -> None:
    _deliver(test_client, _payload("Hello"))
    form_path = _intake_path(_sent(graph)[-1]["text"]["body"])

    graph.side_effect = lambda url, **_: httpx.Response(
        400,
        json={"error": {"code": 131030, "message": "Recipient phone number not in allowed list"}},
        request=httpx.Request("POST", url),
    )
    submitted = test_client.post(form_path, json=_INTAKE_PAYLOAD)
    assert submitted.json()["proactive_sms_sent"] is False

    graph.side_effect = None
    graph.return_value = httpx.Response(
        200, json={"messages": [{"id": "wamid.OUT-replay"}]}, request=httpx.Request("POST", "https://x")
    )
    assert _deliver(test_client, _payload("DONE")).status_code == 200
    assert _sent(graph)[-1]["text"]["body"] == submitted.json()["reply_preview"]


# --- intake files sent over WhatsApp ---------------------------------------------------------


def _filled_template(answers: dict[str, str]) -> bytes:
    """The real downloadable template, filled in column B like a client would."""
    import io

    from openpyxl import load_workbook

    from app.web_forms import _TEMPLATE_PATH

    wb = load_workbook(_TEMPLATE_PATH)
    ws = wb["Intake"]
    for row in ws.iter_rows(min_row=5):
        label = str(row[0].value or "")
        for prefix, answer in answers.items():
            if label.startswith(prefix):
                row[1].value = answer
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_TEMPLATE_ANSWERS = {
    "What does your business do?": "Property management company with 400 rental units in Calgary",
    "Which workflows": "Tenant maintenance requests and lease renewals",
    "Biggest pain points": "Requests arrive by text, email and phone and get lost",
    "Team size": "15",
    "Tools and systems": "Buildium, Outlook, WhatsApp",
    "Specific request 1": "Tenants report issues on WhatsApp with photos",
    "Specific request 2": "Weekly summary email to owners",
}


def test_filled_template_file_completes_intake(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _filled_template(_TEMPLATE_ANSWERS)
    downloads: list[str] = []

    def fake_download(media_id: str, settings=None):
        downloads.append(media_id)
        return data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    monkeypatch.setattr("app.whatsapp_cloud.download_media", fake_download)
    _deliver(test_client, _payload("Hello"))
    assert _deliver(test_client, _payload("Here you go", kind="document")).status_code == 200
    assert "reading it now" in _sent(graph)[-1]["text"]["body"]  # webhook answers before reading

    with get_session_factory()() as db:
        job = db.scalars(select(Job)).one()
        assert job.kind == "read_intake_file" and job.payload["media_id"] == "media-doc-1"
        inbound = db.scalars(select(Message).where(Message.direction == "INBOUND").order_by(Message.created_at)).all()[-1]
        assert inbound.body.startswith("[document: intake.xlsx]")

    assert run_pending_jobs(limit=1) == 1  # reads the file and queues the proposal job
    assert downloads == ["media-doc-1"]
    assert "within 30 minutes" in _sent(graph)[-1]["text"]["body"]
    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert conversation.workflow_step == "DRAFTING"
        doc = db.scalars(select(IntakeDocument)).one()
        assert doc.source == "whatsapp_file" and doc.sha256 and doc.missing_fields == []
        assert doc.intake_record["team_size"] == 15
        assert [r["text"] for r in doc.intake_record["specific_requests"]] == [
            "Tenants report issues on WhatsApp with photos",
            "Weekly summary email to owners",
        ]
        assert all(r["source"] == "document" for r in doc.intake_record["specific_requests"])

    assert run_pending_jobs() == 1  # the proposal agent sends the PDF, then the reply buttons
    document, buttons = _sent(graph)[-2:]
    assert document["type"] == "document" and document["to"] == USER_E164
    assert document["document"]["link"].startswith("https://angadai.up.railway.app/proposal/")
    assert document["document"]["link"].endswith(".pdf")
    assert document["document"]["filename"].startswith("AAS-P-") and document["document"]["filename"].endswith("-v1.pdf")
    assert "answering all 2 of your requests" in document["document"]["caption"]
    assert buttons["type"] == "interactive"
    titles = [b["reply"]["title"] for b in buttons["interactive"]["action"]["buttons"]]
    assert titles == ["Accept", "Request changes", "Not interested"]
    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert conversation.workflow_step == "PROPOSAL_SENT"
        proposal = db.scalars(select(Proposal)).one()
        assert proposal.status == "SENT" and proposal.whatsapp_message_id

    # Tapping a button arrives as its title text. Not interested asks once, with buttons...
    _deliver(test_client, _payload("Not interested", kind="interactive"))
    ask = _sent(graph)[-1]
    assert ask["type"] == "interactive" and "Close your request?" in ask["interactive"]["body"]["text"]
    assert [b["reply"]["title"] for b in ask["interactive"]["action"]["buttons"]] == ["Yes, close it", "No, keep it open"]
    # ...then closes it for good: no automated message can reach the client any more
    _deliver(test_client, _payload("Yes, close it", kind="interactive"))
    assert "closed your request" in _sent(graph)[-1]["text"]["body"]
    sent_before = len(_sent(graph))
    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation))
        assert conversation.workflow_step == "REJECTED"
        assert db.scalars(select(Proposal)).one().status == "REJECTED"
        assert db.scalars(select(Handoff)).all() == []
        assert send_proactive_sms(db, conversation, "Checking in!") is False
    assert len(_sent(graph)) == sent_before


def test_incomplete_template_asks_for_the_rest(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {k: v for k, v in _TEMPLATE_ANSWERS.items() if k not in {"Team size", "Tools and systems"}}
    monkeypatch.setattr(
        "app.whatsapp_cloud.download_media",
        lambda media_id, settings=None: (_filled_template(answers), ""),
    )
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload(kind="document"))
    run_pending_jobs()
    assert "your team size and the tools and systems you use" in _sent(graph)[-1]["text"]["body"]

    _deliver(test_client, _payload("Team size: 15\nTools: Buildium, Outlook"))
    assert "within 30 minutes" in _sent(graph)[-1]["text"]["body"]


@pytest.mark.parametrize(
    "kind,mime_type,filename,expected",
    [
        ("image", "image/jpeg", "", "can't read photos"),
        ("document", "application/zip", "intake.zip", "only read Excel, Word, PDF"),
    ],
)
def test_photos_and_unsupported_files_get_a_helpful_reply(
    test_client: TestClient, graph: MagicMock, kind: str, mime_type: str, filename: str, expected: str
) -> None:
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload(kind=kind, mime_type=mime_type, filename=filename))
    reply = _sent(graph)[-1]["text"]["body"]
    assert expected in reply and "/intake/" in reply
    with get_session_factory()() as db:
        assert db.scalars(select(Job)).all() == []


def test_expired_media_and_unreadable_files_are_explained(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.whatsapp_cloud import MediaUnavailable

    def gone(media_id: str, settings=None):
        raise MediaUnavailable("expired")

    monkeypatch.setattr("app.whatsapp_cloud.download_media", gone)
    _deliver(test_client, _payload("Hello"))
    _deliver(test_client, _payload(kind="document"))
    run_pending_jobs()
    assert "couldn't open that file" in _sent(graph)[-1]["text"]["body"]

    monkeypatch.setattr(
        "app.whatsapp_cloud.download_media",
        lambda media_id, settings=None: (b"not really a spreadsheet", ""),
    )
    _deliver(test_client, _payload(kind="document"))
    run_pending_jobs()
    assert "couldn't open that file" in _sent(graph)[-1]["text"]["body"]
    with get_session_factory()() as db:
        assert db.scalar(select(Conversation)).workflow_step == "AWAITING_INTAKE"


def test_download_media_fetches_url_then_file_with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings
    from app.intake_docs import UnsupportedDocument
    from app.whatsapp_cloud import MediaUnavailable, download_media

    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAtest-token")
    clear_settings_cache()
    calls: list[tuple[str, dict]] = []
    responses: dict[str, httpx.Response] = {}

    def fake_get(url: str, **kwargs):
        calls.append((url, kwargs["headers"]))
        return responses[url]

    http = MagicMock()
    http.get.side_effect = fake_get
    monkeypatch.setattr("app.whatsapp_cloud.get_http_client", lambda: http)
    lookup = "https://graph.facebook.com/v27.0/MEDIA1"
    file_url = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=MEDIA1"
    req = httpx.Request("GET", lookup)
    responses[lookup] = httpx.Response(200, json={"url": file_url, "mime_type": "application/pdf", "file_size": 3}, request=req)
    responses[file_url] = httpx.Response(200, content=b"PDF", request=req)

    assert download_media("MEDIA1", get_settings()) == (b"PDF", "application/pdf")
    assert [c[0] for c in calls] == [lookup, file_url]
    assert all(c[1]["Authorization"] == "Bearer EAAtest-token" for c in calls)

    responses[lookup] = httpx.Response(200, json={"url": file_url, "file_size": 11 * 1024 * 1024}, request=req)
    with pytest.raises(UnsupportedDocument):
        download_media("MEDIA1", get_settings())
    responses[lookup] = httpx.Response(404, json={"error": {"code": 100}}, request=req)
    with pytest.raises(MediaUnavailable):
        download_media("MEDIA1", get_settings())
    responses[lookup] = httpx.Response(503, request=req)
    with pytest.raises(httpx.HTTPStatusError):  # transient: the worker retries
        download_media("MEDIA1", get_settings())


def test_proposal_falls_back_to_a_link_when_the_pdf_cannot_be_made(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.proposal_service import PdfUnavailable

    def no_engine(*args: object, **kwargs: object) -> bytes:
        raise PdfUnavailable("pango missing")

    monkeypatch.setattr("app.proposal_service.render_proposal_pdf", no_engine)
    _deliver(test_client, _payload("Hello"))
    form_path = _intake_path(_sent(graph)[-1]["text"]["body"])
    assert test_client.post(form_path, json=_INTAKE_PAYLOAD).status_code == 200
    run_pending_jobs()

    text, buttons = _sent(graph)[-2:]
    assert text["type"] == "text" and "/proposal/" in text["text"]["body"]
    assert buttons["type"] == "interactive"
    with get_session_factory()() as db:
        assert db.scalars(select(Proposal)).one().status == "SENT"

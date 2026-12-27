"""Unit and integration tests for Angad AI Services SMS intake, RAG discovery, forms, and quoting."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import func, select
from twilio.request_validator import RequestValidator

from app.config import clear_settings_cache, get_settings, normalize_database_url
from app.db import (
    Acceptance,
    Conversation,
    Handoff,
    IntakeDocument,
    Job,
    Message,
    Proposal,
    Quote,
    RequirementsSubmission,
    configure_database,
    get_session_factory,
    init_db,
    utcnow,
)
from app.llm_client import get_http_client
from app.main import app
from app.pricing_engine import calculate_quote, load_pricing_config
from app.rag_analyzer import get_use_case_map
from app.rules import (
    JSONLogFormatter,
    PIIRedactingFilter,
    decrypt_phone,
    encrypt_phone,
    format_sms_auto,
    has_markdown,
    hash_phone,
    normalize_phone,
)
from app.schemas import SizingParameters
from app.worker import run_pending_jobs


class _LogCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(JSONLogFormatter())
        self.addFilter(PIIRedactingFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture()
def test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Provide an isolated database per test (uses TEST_DATABASE_URL if set, else temp SQLite)."""
    monkeypatch.setenv("MOCK_LLM", "true")
    monkeypatch.setenv("VERIFY_TWILIO_SIGNATURE", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://angadai.up.railway.app")
    monkeypatch.setenv("BACKGROUND_URL", "https://angadai.example.com/about")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-twilio-secret-token")
    clear_settings_cache()

    external_db = os.environ.get("TEST_DATABASE_URL")
    db_url = external_db or f"sqlite:///{tmp_path / 'angad_ai_test.db'}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    clear_settings_cache()
    configure_database(db_url)
    init_db()

    if external_db:
        with get_session_factory()() as session:
            session.query(Job).delete()
            session.query(Acceptance).delete()
            session.query(Proposal).delete()
            session.query(IntakeDocument).delete()
            session.query(Quote).delete()
            session.query(RequirementsSubmission).delete()
            session.query(Handoff).delete()
            session.query(Message).delete()
            session.query(Conversation).delete()
            session.commit()

    with TestClient(app) as client:
        yield client


def test_health_endpoint_and_database_url_normalization(test_client: TestClient) -> None:
    resp = test_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "connected"}

    home = test_client.get("/")
    assert home.status_code == 200
    assert "Angad AI Services" in home.text
    assert test_client.get("/chat").status_code == 200

    assert (
        normalize_database_url("postgres://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert normalize_database_url("sqlite:///./test.db") == "sqlite:///./test.db"


def test_whatsapp_phone_normalization_and_pooled_http_client() -> None:
    assert normalize_phone("whatsapp:+1 (416) 555-0199") == "+14165550199"
    assert normalize_phone("416-555-0199") == "+14165550199"
    c1 = get_http_client()
    c2 = get_http_client()
    assert c1 is c2


def test_twilio_full_form_signature_and_message_sid_deduplication(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "super-secret-twilio-token"
    public_base = "https://angadai.up.railway.app"
    monkeypatch.setenv("VERIFY_TWILIO_SIGNATURE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", public_base)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", token)
    clear_settings_cache()

    rebuilt_url = f"{public_base}/webhooks/twilio"
    form = {
        "AccountSid": "AC00000000000000000000000000000000",
        "ApiVersion": "2010-04-01",
        "Body": "Hello",
        "From": "+14165550101",
        "FromCountry": "CA",
        "MessageSid": f"SM{uuid.uuid4().hex[:16]}",
        "NumMedia": "0",
        "NumSegments": "1",
        "SmsStatus": "received",
        "To": "+17375550100",
    }

    # Invalid signature must return 403
    bad = test_client.post(
        "/webhooks/twilio",
        data=form,
        headers={"X-Twilio-Signature": "invalid-signature"},
    )
    assert bad.status_code == 403

    # Valid signature over ALL form fields passes
    valid_sig = RequestValidator(token).compute_signature(rebuilt_url, form)
    good = test_client.post(
        "/webhooks/twilio",
        data=form,
        headers={"X-Twilio-Signature": valid_sig},
    )
    assert good.status_code == 200
    assert "text/xml" in good.headers["content-type"]
    assert "Angad AI Services" in good.text

    with get_session_factory()() as db:
        msg_count_before = db.scalar(select(func.count()).select_from(Message))

    # Duplicate MessageSid returns HTTP 200 <Response/> with zero state mutation
    dup = test_client.post(
        "/webhooks/twilio",
        data=form,
        headers={"X-Twilio-Signature": valid_sig},
    )
    assert dup.status_code == 200
    assert dup.text.strip() == "<Response/>"

    with get_session_factory()() as db:
        assert db.scalar(select(func.count()).select_from(Message)) == msg_count_before


def test_casl_stop_zero_llm_and_start_resume(test_client: TestClient) -> None:
    phone = "+14165550103"

    r1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hello"})
    assert r1.status_code == 200
    assert r1.json()["workflow_step"] == "AWAITING_INTAKE"

    r2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "   stop  "})
    d2 = r2.json()
    assert d2["consent_status"] == "OPTED_OUT"
    assert d2["llm_called"] is False
    assert "unsubscribed" in d2["reply"].lower()
    assert len(d2["reply"]) <= 160

    # Non-START message while OPTED_OUT -> 0 LLM calls, empty reply
    r3 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Individual, 2 users"})
    d3 = r3.json()
    assert d3["consent_status"] == "OPTED_OUT"
    assert d3["llm_called"] is False
    assert d3["reply"] == ""

    # START opts back in deterministically
    r4 = test_client.post("/dev/simulate", json={"phone": phone, "body": "START"})
    d4 = r4.json()
    assert d4["consent_status"] == "OPTED_IN"
    assert d4["llm_called"] is False
    assert len(d4["reply"]) <= 320 and "/intake/" in d4["reply"]  # resumes with the intake links


_INTAKE_PAYLOAD = {
    "business_name": "Maple Dental",
    "business_description": "Three-location family dental clinic in Toronto",
    "workflows": "Appointment booking and answering patient questions",
    "pain_points": "Front desk misses calls and retypes insurance forms",
    "team_size": 12,
    "systems_used": "Gmail, Dentrix, Google Sheets",
    "specific_requests": "WhatsApp booking assistant\n- Patient data must stay in Canada",
}


def _intake_path(reply: str) -> str:
    return re.search(r"/intake/[\w-]+", reply).group()


def test_form_intake_produces_a_proposal(test_client: TestClient) -> None:
    phone = "+14165550201"

    hello = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hello"}).json()
    assert hello["workflow_step"] == "AWAITING_INTAKE"
    assert hello["llm_called"] is False
    token = hello["form_token"]
    assert f"/intake/{token}" in hello["reply"]
    assert "/static/intake-template.xlsx" in hello["reply"]
    assert len(hello["reply"]) <= 320 and not has_markdown(hello["reply"])

    page = test_client.get(f"/intake/{token}")
    assert page.status_code == 200
    assert "Which workflows do you want to improve?" in page.text
    assert "Anything specific you need?" in page.text

    # Browser POST with a required field missing re-renders the form with the values kept
    partial = {k: str(v) for k, v in _INTAKE_PAYLOAD.items() if k != "pain_points"}
    retry = test_client.post(f"/intake/{token}", data=partial)
    assert retry.status_code == 200
    assert "Please complete" in retry.text and "Biggest pain points" in retry.text
    assert "Maple Dental" in retry.text

    done = test_client.post(f"/intake/{token}", data={k: str(v) for k, v in _INTAKE_PAYLOAD.items()})
    assert done.status_code == 200
    assert "within 30 minutes" in done.text
    assert test_client.get(f"/intake/{token}").text.count("We already have your details") == 1
    again = test_client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD)
    assert again.status_code == 409

    with get_session_factory()() as db:
        conv = db.scalar(select(Conversation).where(Conversation.form_token == token))
        assert conv.workflow_step == "DRAFTING"
        doc = db.scalars(select(IntakeDocument)).one()
        assert doc.source == "form" and doc.missing_fields == []
        requests = [(r["id"], r["text"]) for r in doc.intake_record["specific_requests"]]
        assert requests == [("R1", "WhatsApp booking assistant"), ("R2", "Patient data must stay in Canada")]
        assert doc.intake_record["systems_used"] == ["Gmail", "Dentrix", "Google Sheets"]
        job = db.scalars(select(Job)).one()
        assert job.kind == "draft_proposal" and job.status == "queued"
        assert 24 <= (job.deadline_at.replace(tzinfo=None) - job.created_at.replace(tzinfo=None)).total_seconds() / 60 <= 26

    # The web chat picks up the confirmation by itself after the form is submitted in another tab
    waiting = test_client.post("/dev/chat-history", json={"phone": phone}).json()
    assert waiting["workflow_step"] == "DRAFTING" and "within 30 minutes" in waiting["items"][-1]["text"]

    # DONE replays the confirmation; other messages are kept for the proposal agent
    replay = test_client.post("/dev/simulate", json={"phone": phone, "body": "DONE"}).json()
    assert "within 30 minutes" in replay["reply"]
    note = test_client.post("/dev/simulate", json={"phone": phone, "body": "Also we use Slack"}).json()
    assert note["workflow_step"] == "DRAFTING" and note["llm_called"] is False

    # The proposal agent drafts, checks, prices and publishes the proposal
    assert run_pending_jobs() == 1
    with get_session_factory()() as db:
        conv = db.scalar(select(Conversation).where(Conversation.form_token == token))
        assert conv.workflow_step == "PROPOSAL_SENT"
        assert conv.collected_fields["intake_notes"] == ["Also we use Slack"]
        proposal = db.scalars(select(Proposal)).one()
        assert proposal.status == "SENT" and proposal.version == 1 and proposal.sent_at is not None
        assert [r["id"] for r in proposal.requests] == ["R1", "R2"]
        assert sorted(c["request_id"] for c in proposal.draft["request_coverage"]) == ["R1", "R2"]
        assert proposal.pricing["total_build_usd"] > 0
        assert any(i["item"] == "Canadian Data Residency Hardening" for i in proposal.pricing["build_items"])
        assert proposal.audit["rounds"][0] == {"step": "devise", "errors": []}
        proposal_token = proposal.token

    # The web chat shows the proposal by itself: it is in the chat history once sent
    history = test_client.post("/dev/chat-history", json={"phone": phone}).json()
    assert history["workflow_step"] == "PROPOSAL_SENT"
    roles = [item["role"] for item in history["items"]]
    assert roles[0] == "user" and roles[-1] == "proposal"
    assert f"/proposal/{proposal_token}" in history["items"][-1]["text"]
    assert "Also we use Slack" in [i["text"] for i in history["items"]]

    replay = test_client.post("/dev/simulate", json={"phone": phone, "body": "DONE"}).json()
    assert replay["workflow_step"] == "PROPOSAL_SENT"
    assert f"/proposal/{proposal_token}" in replay["reply"] and "answering all 2 of your requests" in replay["reply"]
    assert len(replay["reply"]) <= 320 and replay["reply"].endswith(proposal_token)

    page = test_client.get(f"/proposal/{proposal_token}")
    assert page.status_code == 200 and page.headers["x-robots-tag"] == "noindex"
    assert "Your requests" in page.text and "Patient data must stay in Canada" in page.text
    assert "Covered, with a condition" in page.text and "Download PDF" in page.text
    pdf = test_client.get(f"/proposal/{proposal_token}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    pdf_text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
    assert "R1" in pdf_text and "R2" in pdf_text and "Phase 1 subtotal" in pdf_text
    for rendered in (page.text, pdf_text):
        assert rendered.index("Phase 1 build") < rendered.index("Phase 1 deliverables") < rendered.index("Your requests")
        assert rendered.index("Your requests") < rendered.index("Proposed use cases")
        assert "Estimated running costs" in rendered
    assert test_client.get("/proposal/not-a-real-token").status_code == 404

    # Greetings get the link and the options, not a handoff
    for small_talk in ("Hello", "thanks!", "ok"):
        hi = test_client.post("/dev/simulate", json={"phone": phone, "body": small_talk}).json()
        assert hi["workflow_step"] == "PROPOSAL_SENT", small_talk
        assert f"/proposal/{proposal_token}" in hi["reply"] and "Request changes" in hi["reply"]
        assert [b["title"] for b in hi["reply_buttons"]] == ["Accept", "Request changes", "Not interested"]

    # Phase 3: a change request produces version 2 automatically
    ask = test_client.post("/dev/simulate", json={"phone": phone, "body": "Request changes"}).json()
    assert ask["workflow_step"] == "PROPOSAL_SENT" and "What would you like to change" in ask["reply"]
    change = test_client.post(
        "/dev/simulate", json={"phone": phone, "body": "Please add a Slack alert when a new booking comes in"}
    ).json()
    assert change["workflow_step"] == "REVISING" and "updating your proposal" in change["reply"]
    assert run_pending_jobs() == 1
    with get_session_factory()() as db:
        v1, v2 = db.scalars(select(Proposal).order_by(Proposal.version)).all()
        assert (v1.status, v2.status) == ("SUPERSEDED", "SENT") and v1.ref == v2.ref and v2.version == 2
        assert [r["id"] for r in v2.requests] == ["R1", "R2", "R3"]
        assert v2.requests[2]["text"].startswith("Please add a Slack alert") and v2.requests[2]["source"] == "message"
        assert sorted(c["request_id"] for c in v2.draft["request_coverage"]) == ["R1", "R2", "R3"]
        v2_token, v2_id, v2_hash = v2.token, v2.id, v2.content_hash
    replay = test_client.post("/dev/simulate", json={"phone": phone, "body": "DONE"}).json()
    assert "Your updated proposal (v2) is ready" in replay["reply"] and v2_token in replay["reply"]
    page = test_client.get(f"/proposal/{v2_token}").text
    assert "What changed in version 2" in page and "R3" in page
    old_page = test_client.get(f"/proposal/{proposal_token}")
    assert old_page.status_code == 200 and "replaced by version 2" in old_page.text

    # Accept -> CONFIRM locks exactly version 2
    accept = test_client.post("/dev/simulate", json={"phone": phone, "body": "Accept"}).json()
    assert accept["workflow_step"] == "AWAITING_SCOPE_CONFIRM"
    assert "v2" in accept["reply"] and "Reply CONFIRM" in accept["reply"] and v2_token in accept["reply"]
    assert [b["title"] for b in accept["reply_buttons"]] == ["CONFIRM", "Request changes"]
    confirm = test_client.post("/dev/simulate", json={"phone": phone, "body": "CONFIRM"}).json()
    assert confirm["workflow_step"] == "ACCEPTED" and "is locked" in confirm["reply"]
    with get_session_factory()() as db:
        acceptance = db.scalars(select(Acceptance)).one()
        assert acceptance.proposal_id == v2_id and acceptance.version == 2 and acceptance.content_hash == v2_hash
        assert acceptance.confirm_message_sid.startswith("SIM-")
        assert db.get(Proposal, v2_id).status == "ACCEPTED"
        assert db.scalars(select(Handoff)).all() == []
    later = test_client.post("/dev/simulate", json={"phone": phone, "body": "hello?"}).json()
    assert later["workflow_step"] == "ACCEPTED" and "locked" in later["reply"]
    accepted_page = test_client.get(f"/proposal/{v2_token}").text
    assert "Phase 1 of this version was confirmed" in accepted_page


def test_chat_text_intake_asks_only_for_missing_fields(test_client: TestClient) -> None:
    phone = "+14165550202"
    test_client.post("/dev/simulate", json={"phone": phone, "body": "Hi"})

    short = test_client.post("/dev/simulate", json={"phone": phone, "body": "What do you need from me?"}).json()
    assert short["llm_called"] is False
    assert "/intake/" in short["reply"]

    first = test_client.post(
        "/dev/simulate",
        json={
            "phone": phone,
            "body": (
                "What does your business do: We sell handmade furniture online and ship from Montreal\n"
                "Workflows: answering order status questions and writing product descriptions\n"
                "Request: a chatbot on our Shopify store"
            ),
        },
    ).json()
    assert first["workflow_step"] == "AWAITING_INTAKE" and first["llm_called"] is True
    assert "your biggest pain points, your team size and the tools and systems you use" in first["reply"]
    assert first["collected_fields"]["intake_missing"] == ["pain_points", "team_size", "systems_used"]

    second = test_client.post(
        "/dev/simulate",
        json={"phone": phone, "body": "Pain points: slow replies\nTeam size: 6\nTools: Shopify, Gmail"},
    ).json()
    assert second["workflow_step"] == "DRAFTING"
    assert "within 30 minutes" in second["reply"]

    with get_session_factory()() as db:
        docs = db.scalars(select(IntakeDocument).order_by(IntakeDocument.received_at)).all()
        assert [d.source for d in docs] == ["text", "text"]
        final = docs[-1].intake_record
        assert final["team_size"] == 6 and final["systems_used"] == ["Shopify", "Gmail"]
        assert final["specific_requests"][0] == {"id": "R1", "text": "a chatbot on our Shopify store", "source": "message"}
        assert db.get(Conversation, uuid.UUID(second["conversation_id"])).collected_fields["intake_notes"] == [
            "What do you need from me?"
        ]


def test_detailed_first_message_is_used_as_intake(test_client: TestClient) -> None:
    body = (
        "Hello! What does your business do: We run a busy accounting firm in Ottawa serving small "
        "businesses and freelancers with bookkeeping and tax filing every year\n"
        "Workflows: client onboarding\nPain points: chasing documents\nTeam size: 9\nTools: QuickBooks, Outlook"
    )
    first = test_client.post("/dev/simulate", json={"phone": "+14165550203", "body": body}).json()
    assert first["workflow_step"] == "DRAFTING"
    assert first["llm_called"] is True


def test_intake_template_download_and_legacy_links(test_client: TestClient) -> None:
    resp = test_client.get("/static/intake-template.xlsx")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/vnd.openxmlformats")
    token = test_client.post("/dev/simulate", json={"phone": "+14165550204", "body": "Hi"}).json()["form_token"]
    legacy = test_client.get(f"/req/individual/{token}", follow_redirects=False)
    assert legacy.status_code == 307 and legacy.headers["location"] == f"/intake/{token}"
    assert test_client.get("/intake/not-a-real-token").status_code == 404


def test_conversation_from_old_quote_flow_restarts_with_intake(test_client: TestClient) -> None:
    settings = get_settings()
    phone = "+14165550205"
    with get_session_factory()() as db:
        db.add(Conversation(
            tenant_id=settings.default_tenant_id,
            phone_hash=hash_phone(phone, f"simulator:{settings.phone_hash_salt}"),
            phone_masked="***-0205",
            workflow_step="CLARIFYING",
            client_type="individual",
            collected_fields={"clarifying_turns": 1},
        ))
        db.commit()
    reply = test_client.post("/dev/simulate", json={"phone": phone, "body": "3000 messages"}).json()
    assert reply["workflow_step"] == "AWAITING_INTAKE"
    assert "/intake/" in reply["reply"]


@pytest.fixture()
def twilio_rest(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setenv("VERIFY_TWILIO_SIGNATURE", "true")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC_TEST_123")
    clear_settings_cache()
    client_class = MagicMock()
    messages = client_class.return_value.messages
    messages.create.return_value.sid = f"SM{uuid.uuid4().hex}"
    monkeypatch.setattr("app.ingest.TwilioRestClient", client_class)
    return messages


def _signed_webhook(client: TestClient, sender: str, to: str, body: str, sid: str):
    settings = get_settings()
    form = {"From": sender, "To": to, "Body": body, "MessageSid": sid}
    signature = RequestValidator(settings.twilio_auth_token).compute_signature(
        f"{settings.public_base_url}/webhooks/twilio", form
    )
    response = client.post("/webhooks/twilio", data=form, headers={"X-Twilio-Signature": signature})
    assert response.status_code == 200
    return ElementTree.fromstring(response.content).findtext("Message")


@pytest.mark.parametrize("latest_channel", ["sms", "whatsapp"])
def test_proactive_send_uses_latest_signed_route(
    test_client: TestClient, twilio_rest: MagicMock, latest_channel: str
) -> None:
    sms = ("+14165550299", "+17375550199")
    whatsapp = ("whatsapp:+14165550299", "whatsapp:+14155550123")
    first, latest = (sms, whatsapp) if latest_channel == "whatsapp" else (whatsapp, sms)
    first_sid = f"SM{uuid.uuid4().hex}"
    assert "Angad AI Services" in _signed_webhook(test_client, *first, "Hello", first_sid)
    reply = _signed_webhook(test_client, *latest, "Solo founder, 1 user", f"SM{uuid.uuid4().hex}")
    form_path = _intake_path(reply)
    assert _signed_webhook(test_client, *first, "Hello", first_sid) is None

    sub = test_client.post(form_path, json=_INTAKE_PAYLOAD)
    assert sub.status_code == 200
    assert sub.json()["proactive_sms_sent"] is True
    twilio_rest.create.assert_called_once_with(
        to=latest[0], from_=latest[1], body=sub.json()["reply_preview"]
    )


def test_simulator_isolated_from_twilio(
    test_client: TestClient, twilio_rest: MagicMock
) -> None:
    phone, sender, sid = "+14165550299", "+17375550199", f"SM{uuid.uuid4().hex}"
    _signed_webhook(test_client, phone, sender, "Hi", sid)
    start = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hi", "message_sid": sid})
    assert start.json()["deduplicated"] is False
    reply = test_client.post("/dev/simulate", json={"phone": phone, "body": "Solo founder, 1 user"})
    form_path = "/intake/" + reply.json()["form_token"]

    real_reply = _signed_webhook(test_client, phone, sender, "Solo founder, 1 user", f"SM{uuid.uuid4().hex}")
    assert "/intake/" in real_reply
    assert form_path not in real_reply
    assert test_client.post(form_path, json=_INTAKE_PAYLOAD).json()["proactive_sms_sent"] is False
    twilio_rest.create.assert_not_called()


def test_existing_form_recovers_route_on_next_signed_inbound(
    test_client: TestClient, twilio_rest: MagicMock
) -> None:
    phone = "+14165550299"
    token = uuid.uuid4().hex
    settings = get_settings()
    with get_session_factory()() as db:
        # Older rows kept a recipient only, with no record of the original Twilio sender.
        db.add(Conversation(
            tenant_id=settings.default_tenant_id, phone_hash=hash_phone(phone, settings.phone_hash_salt),
            phone_encrypted=encrypt_phone(phone), form_token=token,
            workflow_step="AWAITING_INTAKE",
        ))
        db.commit()

    submitted = test_client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD)
    assert submitted.json()["proactive_sms_sent"] is False
    twilio_rest.create.assert_not_called()
    prompt = _signed_webhook(
        test_client, f"whatsapp:{phone}", "whatsapp:+14155550123", "DONE", f"SM{uuid.uuid4().hex}"
    )
    assert prompt == submitted.json()["reply_preview"]
    with get_session_factory()() as db:
        conversation = db.scalar(select(Conversation).where(Conversation.form_token == token))
        assert decrypt_phone(conversation.phone_encrypted) == f"whatsapp:{phone}"
        assert decrypt_phone(conversation.twilio_from_encrypted) == "whatsapp:+14155550123"


def test_deterministic_pricing_engine_exact_math() -> None:
    """Prove pure-Python arithmetic matches knowledge_base/tech_stack_pricing.yaml exactly."""
    cfg = load_pricing_config()
    catalog = get_use_case_map()

    # Case A: Individual, 2 low-complexity use cases, 2000 reqs/mo, 2 integrations, cloud, no compliance add-ons
    selected_ind = [catalog["email_calendar_copilot"], catalog["crm_pipeline_automation"]]
    additional_ind = [catalog["rag_knowledge_assistant"]]
    sizing_ind = SizingParameters(
        monthly_volume=2000,
        integrations_count=2,
        hosting_mode="cloud",
        compliance_flags=[],
    )
    calc_ind = calculate_quote(
        client_type="individual",
        selected_use_cases=selected_ind,
        additional_use_cases=additional_ind,
        sizing_params=sizing_ind,
    )
    # Expected service fees: base 1500 + low 1200 + low 1200 + 2*400 integrations = 4700
    assert calc_ind.onetime_build_usd == (
        cfg["service_fees"]["base_architecture_usd"]["individual"]
        + 2 * cfg["service_fees"]["per_use_case_build_usd"]["low"]
        + 2 * cfg["service_fees"]["integration_addon_per_system_usd"]
    )
    assert calc_ind.onetime_build_usd == 4700
    assert calc_ind.monthly_retainer_usd == 350
    # Expected monthly tech: LLM min $5 + starter app $20 + starter pg $15 + webhook $25 = $65
    assert calc_ind.monthly_tech_est_usd == 65
    assert calc_ind.monthly_tech_low_usd == round(65 * 0.85)
    assert calc_ind.monthly_tech_high_usd == round(65 * 1.15)

    # Case B: Org, 1 high + 1 medium use case, 20000 reqs/mo, 3 integrations, private_llm + canada_residency + pii_soc2
    selected_org = [catalog["compliance_policy_qa"], catalog["sms_whatsapp_lead_intake"]]
    additional_org = [catalog["reporting_bi_analyst"]]
    sizing_org = SizingParameters(
        monthly_volume=20000,
        integrations_count=3,
        hosting_mode="private_llm",
        compliance_flags=["canada_residency", "pii_soc2"],
    )
    calc_org = calculate_quote(
        client_type="organization",
        selected_use_cases=selected_org,
        additional_use_cases=additional_org,
        sizing_params=sizing_org,
    )
    # Service fees: base 4500 + high 4500 + medium 2500 + 3*400 + canada 800 + pii_soc2 1800 + private_llm 2500 = 17800
    assert calc_org.onetime_build_usd == 17800
    assert calc_org.monthly_retainer_usd == 1250
    # Tech stack: private_llm 650 + growth app 60 + growth pg 50 + twilio (round(20000*2*0.0079)=316 + 2 + 15 = 333) + webhook 25 = 1118
    assert calc_org.monthly_tech_est_usd == 1118


def test_human_handoff_and_post_handoff_zero_llm(test_client: TestClient) -> None:
    phone = "+14165550301"
    r1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Can I speak directly with Angad?"})
    d1 = r1.json()
    assert d1["workflow_step"] == "HANDED_OFF"
    assert d1["handed_off"] is True
    assert d1["handoff_reason"] == "CUSTOMER_REQUESTED_HUMAN"
    assert d1["llm_called"] is False
    assert "angad" in d1["reply"].lower()
    assert len(d1["reply"]) <= 160

    r2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Actually we have 20 users"})
    d2 = r2.json()
    assert d2["workflow_step"] == "HANDED_OFF"
    assert d2["llm_called"] is False


def test_pipeda_no_pii_or_encrypted_tokens_in_logs(test_client: TestClient) -> None:
    raw_phone = "+14165559876"
    raw_email = "founder@acme-ontario.ca"
    raw_postal = "M5V 2T6"
    sample_fernet = encrypt_phone(raw_phone)

    capture = _LogCaptureHandler()
    loggers = [
        logging.getLogger("angad_ai"),
        logging.getLogger("angad_ai.ingest"),
        logging.getLogger("angad_ai.engine"),
        logging.getLogger("angad_ai.web"),
        logging.getLogger("angad_ai.api"),
    ]
    for lg in loggers:
        lg.addHandler(capture)

    try:
        logging.getLogger("angad_ai.ingest").info(
            f"Trace phone={raw_phone} email={raw_email} postal={raw_postal} enc={sample_fernet}",
            extra={"conversation_id": "test-conv", "workflow_step": "CLASSIFYING", "latency_ms": 1.1, "llm_called": False},
        )
        r1 = test_client.post("/dev/simulate", json={"phone": raw_phone, "body": f"Hello, email {raw_email} {raw_postal}"})
        assert r1.status_code == 200
    finally:
        for lg in loggers:
            lg.removeHandler(capture)

    combined = "\n".join(capture.lines)
    assert raw_phone not in combined
    assert "4165559876" not in combined
    assert raw_email not in combined
    assert raw_postal not in combined
    assert sample_fernet not in combined
    assert "gAAAAA" not in combined

    parsed = [json.loads(line) for line in capture.lines]
    turns = [p for p in parsed if p.get("event") == "turn_processed"]
    assert len(turns) >= 1
    assert turns[-1]["conversation_id"] is not None
    assert isinstance(turns[-1]["latency_ms"], (int, float))


def test_sms_markdown_stripping_and_length_caps() -> None:
    noisy = "# Heading\n- **Bold** *italic* `code` " + "word " * 40
    short = format_sms_auto(noisy)
    assert len(short) <= 160
    assert not has_markdown(short)

    with_url = (
        "**Quote ready:** View your full breakdown at "
        "https://api-production-7a272805.up.railway.app/quote/abc__123_token "
        + "details " * 45
    )
    long_sms = format_sms_auto(with_url)
    assert len(long_sms) <= 320
    assert "https://api-production-7a272805.up.railway.app/quote/abc__123_token" in long_sms
    assert not has_markdown(long_sms)


def test_followups_and_multi_tenant_isolation(test_client: TestClient) -> None:
    r_a = test_client.post("/dev/simulate", json={"phone": "+14165550401", "body": "Hello", "tenant_id": "tenant-a"})
    r_b = test_client.post("/dev/simulate", json={"phone": "+14165550401", "body": "Hello", "tenant_id": "tenant-b"})
    assert r_a.json()["conversation_id"] != r_b.json()["conversation_id"]

    # Opt-out and handoff threads must be excluded from /jobs/followups
    r_opt = test_client.post("/dev/simulate", json={"phone": "+14165550402", "body": "STOP", "tenant_id": "tenant-a"})
    r_ho = test_client.post("/dev/simulate", json={"phone": "+14165550403", "body": "Talk to Angad", "tenant_id": "tenant-a"})

    quiet = utcnow() - timedelta(hours=50)  # past the first reminder (48 h)
    with get_session_factory()() as db:
        for cid in (r_a.json()["conversation_id"], r_opt.json()["conversation_id"], r_ho.json()["conversation_id"]):
            conv = db.get(Conversation, uuid.UUID(cid))
            assert conv is not None
            conv.waiting_since = quiet
        db.commit()

    f_resp = test_client.post("/jobs/followups", json={"tenant_id": "tenant-a"})
    assert f_resp.status_code == 200
    fdata = f_resp.json()
    assert fdata["count"] == 1 and fdata["reminders"] == 1 and fdata["archived"] == 0
    item = fdata["nudges"][0]
    assert item["conversation_id"] == r_a.json()["conversation_id"]
    assert item["action"] == "reminder_1" and item["delivered"] and item["channel"] == "web"
    assert len(item["nudge_text"]) <= 320
    assert "/intake/" in item["nudge_text"]

"""Unit and integration tests for Angad AI Services SMS intake, RAG discovery, forms, and quoting."""

from __future__ import annotations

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
from sqlalchemy import func, select
from twilio.request_validator import RequestValidator

from app.config import clear_settings_cache, get_settings, normalize_database_url
from app.db import (
    Conversation,
    Handoff,
    Job,
    Message,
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
    format_sms,
    format_sms_auto,
    has_markdown,
    hash_phone,
    normalize_phone,
)
from app.schemas import SizingParameters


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
    assert r1.json()["workflow_step"] == "CLASSIFYING"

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
    assert len(d4["reply"]) <= 160


def test_full_individual_end_to_end_flow(test_client: TestClient) -> None:
    phone = "+14165550201"

    # 1. INITIAL_CONTACT -> CLASSIFYING
    t1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hello"})
    d1 = t1.json()
    assert d1["workflow_step"] == "CLASSIFYING"
    assert "Angad AI Services" in d1["reply"]
    assert "https://angadai.example.com/about" in d1["reply"]
    assert "<=10" in d1["reply"]
    assert len(d1["reply"]) <= 320

    # 2. CLASSIFYING -> AWAITING_REQ_FORM (<=10 users -> individual)
    t2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Individual, team of 3 users"})
    d2 = t2.json()
    assert d2["workflow_step"] == "AWAITING_REQ_FORM"
    assert d2["client_type"] == "individual"
    assert d2["form_token"] is not None
    assert f"/req/individual/{d2['form_token']}" in d2["reply"]
    assert len(d2["reply"]) <= 320

    # 3. GET individual HTML form
    form_get = test_client.get(f"/req/individual/{d2['form_token']}")
    assert form_get.status_code == 200
    assert "Individual / Small Team" in form_get.text

    # 4. POST individual requirements form (browser form-urlencoded)
    form_post = test_client.post(
        f"/req/individual/{d2['form_token']}",
        data={
            "name": "Alex Rivera",
            "role": "Founder",
            "team_size": "3",
            "bottlenecks": "Slow Gmail triage, manual PDF invoice extraction, and missed SMS leads.",
            "daily_tools": ["Gmail", "Google Drive", "Notion", "PDFs & Docs"],
            "other_tools": "HubSpot",
            "goal_30_day": "Automate lead intake and internal PDF Q&A within 30 days.",
            "monthly_volume": "2500",
            "timeline": "30 days",
            "budget_band": "$2k-$5k",
        },
    )
    assert form_post.status_code == 200
    assert "DONE" in form_post.text

    # 5. Text DONE -> delivers clarifying question(s) via TwiML
    t3 = test_client.post("/dev/simulate", json={"phone": phone, "body": "DONE"})
    d3 = t3.json()
    assert d3["workflow_step"] == "CLARIFYING"
    assert d3["llm_called"] is False
    assert len(d3["reply"]) <= 160
    assert not has_markdown(d3["reply"])

    # 6. Answer clarifying question -> deterministic pricing -> QUOTED
    t4 = test_client.post(
        "/dev/simulate",
        json={
            "phone": phone,
            "body": "About 3000 messages per month, Gmail and HubSpot (2 integrations), standard cloud hosting, 30 days.",
        },
    )
    d4 = t4.json()
    assert d4["workflow_step"] == "QUOTED"
    assert d4["quote_token"] is not None
    assert d4["quote_ref"] is not None and d4["quote_ref"].startswith("AAS-IND-")
    assert f"/quote/{d4['quote_token']}" in d4["reply"]
    assert "Additional use cases proposed" in d4["reply"]
    assert len(d4["reply"]) <= 320
    assert not has_markdown(d4["reply"])

    # 7. Verify HTML & JSON quote endpoints
    q_html = test_client.get(f"/quote/{d4['quote_token']}")
    assert q_html.status_code == 200
    assert d4["quote_ref"] in q_html.text
    assert "Additional use cases proposed" in q_html.text

    q_json = test_client.get(f"/quote/{d4['quote_token']}.json")
    assert q_json.status_code == 200
    qd = q_json.json()
    assert qd["client_type"] == "individual"
    assert qd["additional_use_cases_heading"] == "Additional use cases proposed"
    assert qd["monthly_tech_low_usd"] <= qd["monthly_tech_est_usd"] <= qd["monthly_tech_high_usd"]
    assert qd["onetime_build_usd"] > 0
    assert qd["monthly_retainer_usd"] == 350


def test_full_organization_end_to_end_flow(test_client: TestClient) -> None:
    phone = "+14165550202"

    # 1. INITIAL_CONTACT -> CLASSIFYING
    t1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hi there"})
    assert t1.json()["workflow_step"] == "CLASSIFYING"

    # 2. CLASSIFYING -> AWAITING_REQ_FORM (>10 users -> organization)
    t2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Business owner, 45 employees"})
    d2 = t2.json()
    assert d2["workflow_step"] == "AWAITING_REQ_FORM"
    assert d2["client_type"] == "organization"
    assert f"/req/org/{d2['form_token']}" in d2["reply"]

    # 3. GET & POST org form (JSON mode)
    assert test_client.get(f"/req/org/{d2['form_token']}").status_code == 200
    post_resp = test_client.post(
        f"/req/org/{d2['form_token']}",
        json={
            "company_name": "Maple Financial Corp",
            "industry": "Financial Services",
            "total_headcount": 45,
            "expected_ai_users": 30,
            "target_departments": ["Customer Support", "Legal & Compliance", "Operations & Finance"],
            "workflow_notes": "Need compliance policy Q&A with SOC2/Canada residency, support ticket triage, and invoice OCR.",
            "existing_tech_stack": "Salesforce, Zendesk, Postgres, Slack",
            "compliance_needs": ["canada_residency", "pii_soc2"],
            "hosting_preference": "cloud",
            "monthly_volume": "20000",
            "kb_size": "large",
            "kpis_timeline": "Reduce support SLA by 40% in 60 days",
        },
    )
    assert post_resp.status_code == 200
    assert post_resp.json()["workflow_step"] == "USE_CASE_SELECTION"

    # 4. Text DONE -> receives numbered Selected Use Cases shortlist (<=160 chars)
    t3 = test_client.post("/dev/simulate", json={"phone": phone, "body": "DONE"})
    d3 = t3.json()
    assert d3["workflow_step"] == "USE_CASE_SELECTION"
    assert "Selected Use Cases:" in d3["reply"]
    assert "1)" in d3["reply"]
    assert len(d3["reply"]) <= 160

    # 5. Confirm use cases 1 and 2 -> 2nd LLM pass -> CLARIFYING
    t4 = test_client.post("/dev/simulate", json={"phone": phone, "body": "1, 2"})
    d4 = t4.json()
    assert d4["workflow_step"] == "CLARIFYING"
    assert d4["llm_called"] is True
    assert len(d4["collected_fields"]["confirmed_use_case_ids"]) == 2
    assert len(d4["reply"]) <= 160

    # 6. Answer sizing clarification -> deterministic pricing -> QUOTED
    t5 = test_client.post(
        "/dev/simulate",
        json={
            "phone": phone,
            "body": "Expecting 25000 queries/month, 4 integrations, private LLM with Canada residency and SOC2, 60 days.",
        },
    )
    d5 = t5.json()
    assert d5["workflow_step"] == "QUOTED"
    assert d5["quote_ref"].startswith("AAS-ORG-")
    assert "Additional use cases to explore" in d5["reply"]
    assert f"/quote/{d5['quote_token']}" in d5["reply"]
    assert len(d5["reply"]) <= 320

    q_json = test_client.get(f"/quote/{d5['quote_token']}.json").json()
    assert q_json["client_type"] == "organization"
    assert q_json["additional_use_cases_heading"] == "Additional use cases to explore"
    assert q_json["sizing_params"]["hosting_mode"] == "private_llm"
    assert q_json["monthly_retainer_usd"] == 1250
    assert any("Private" in item["item"] for item in q_json["tech_stack_breakdown"])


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


_INDIVIDUAL_PAYLOAD = {
    "name": "Sam",
    "role": "Consultant",
    "team_size": 1,
    "bottlenecks": "Email triage and proposal drafting",
    "goal_30_day": "Save 5 hours a week",
}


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
    form_path = re.search(r"/req/individual/[A-Za-z0-9_-]+", reply).group()
    assert _signed_webhook(test_client, *first, "Hello", first_sid) is None

    sub = test_client.post(form_path, json=_INDIVIDUAL_PAYLOAD)
    assert sub.status_code == 200
    assert sub.json()["proactive_sms_sent"] is True
    twilio_rest.create.assert_called_once_with(
        to=latest[0], from_=latest[1], body=sub.json()["next_sms_preview"]
    )


def test_simulator_isolated_from_twilio(
    test_client: TestClient, twilio_rest: MagicMock
) -> None:
    phone, sender, sid = "+14165550299", "+17375550199", f"SM{uuid.uuid4().hex}"
    _signed_webhook(test_client, phone, sender, "Hi", sid)
    start = test_client.post("/dev/simulate", json={"phone": phone, "body": "Hi", "message_sid": sid})
    assert start.json()["deduplicated"] is False
    reply = test_client.post("/dev/simulate", json={"phone": phone, "body": "Solo founder, 1 user"})
    form_path = "/req/individual/" + reply.json()["form_token"]

    real_reply = _signed_webhook(test_client, phone, sender, "Solo founder, 1 user", f"SM{uuid.uuid4().hex}")
    assert "/req/individual/" in real_reply
    assert form_path not in real_reply
    assert test_client.post(form_path, json=_INDIVIDUAL_PAYLOAD).json()["proactive_sms_sent"] is False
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
            phone_encrypted=encrypt_phone(phone), form_token=token, client_type="individual",
            workflow_step="AWAITING_REQ_FORM",
        ))
        db.commit()

    submitted = test_client.post(f"/req/individual/{token}", json=_INDIVIDUAL_PAYLOAD)
    assert submitted.json()["proactive_sms_sent"] is False
    twilio_rest.create.assert_not_called()
    prompt = _signed_webhook(
        test_client, f"whatsapp:{phone}", "whatsapp:+14155550123", "DONE", f"SM{uuid.uuid4().hex}"
    )
    assert prompt == submitted.json()["next_sms_preview"]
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

    stale = utcnow() - timedelta(hours=36)
    with get_session_factory()() as db:
        for cid in (r_a.json()["conversation_id"], r_opt.json()["conversation_id"], r_ho.json()["conversation_id"]):
            conv = db.get(Conversation, uuid.UUID(cid))
            assert conv is not None
            conv.updated_at = stale
        db.commit()

    f_resp = test_client.post("/jobs/followups", json={"idle_hours": 24, "tenant_id": "tenant-a"})
    assert f_resp.status_code == 200
    fdata = f_resp.json()
    assert fdata["count"] == 1
    assert fdata["nudges"][0]["conversation_id"] == r_a.json()["conversation_id"]
    assert len(fdata["nudges"][0]["nudge_text"]) <= 160

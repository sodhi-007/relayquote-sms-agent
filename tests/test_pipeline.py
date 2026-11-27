"""Unit and integration tests for the RelayQuote Ontario Auto Pre-Quote SMS Engine."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from twilio.request_validator import RequestValidator

from app.config import clear_settings_cache, normalize_database_url
from app.db import (
    BMSSubmission,
    Conversation,
    Handoff,
    Message,
    configure_database,
    get_session_factory,
    init_db,
    utcnow,
)
from app.main import app
from app.rules import JSONLogFormatter, PIIRedactingFilter, format_sms, has_markdown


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
    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-twilio-secret-token")
    clear_settings_cache()

    external_db = os.environ.get("TEST_DATABASE_URL")
    if external_db:
        db_url = external_db
    else:
        db_url = f"sqlite:///{tmp_path / 'relayquote_test.db'}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    clear_settings_cache()
    configure_database(db_url)
    init_db()

    # Clean tables when reusing an external Postgres DB across tests
    if external_db:
        with get_session_factory()() as session:
            session.query(BMSSubmission).delete()
            session.query(Handoff).delete()
            session.query(Message).delete()
            session.query(Conversation).delete()
            session.commit()

    with TestClient(app) as client:
        yield client


def test_health_endpoint(test_client: TestClient) -> None:
    resp = test_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "connected"}


def test_database_url_normalization() -> None:
    assert (
        normalize_database_url("postgres://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql+psycopg://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert normalize_database_url("sqlite:///./test.db") == "sqlite:///./test.db"


def test_twilio_webhook_twiml_and_message_sid_deduplication(test_client: TestClient) -> None:
    sid = f"SM{uuid.uuid4().hex[:16]}"
    form = {
        "MessageSid": sid,
        "From": "+14165550101",
        "Body": "Hi, my postal code is M5V 2T6 and I'm 32 years old.",
    }
    first = test_client.post("/webhooks/twilio", data=form)
    assert first.status_code == 200
    assert "text/xml" in first.headers["content-type"]
    assert "<Response>" in first.text and "<Message>" in first.text

    # Exact duplicate delivery must return HTTP 200 with empty <Response/> and zero state mutation
    with get_session_factory()() as db:
        msg_count_before = db.scalar(select(func.count()).select_from(Message))

    duplicate = test_client.post("/webhooks/twilio", data=form)
    assert duplicate.status_code == 200
    assert "text/xml" in duplicate.headers["content-type"]
    assert duplicate.text.strip() == "<Response/>"

    with get_session_factory()() as db:
        msg_count_after = db.scalar(select(func.count()).select_from(Message))
        assert msg_count_after == msg_count_before


def test_twilio_signature_verification_enforced(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "super-secret-twilio-token"
    public_base = "https://relayquote-prod.up.railway.app"
    monkeypatch.setenv("VERIFY_TWILIO_SIGNATURE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", public_base)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", token)
    clear_settings_cache()

    rebuilt_url = f"{public_base}/webhooks/twilio"
    form = {
        "AccountSid": "AC00000000000000000000000000000000",
        "ApiVersion": "2010-04-01",
        "Body": "I'd like an auto quote",
        "From": "+14165550102",
        "FromCountry": "CA",
        "MessageSid": f"SM{uuid.uuid4().hex[:16]}",
        "NumMedia": "0",
        "NumSegments": "1",
        "SmsStatus": "received",
        "To": "+17372508034",
    }

    # Missing/invalid signature must be rejected with 403
    bad = test_client.post(
        "/webhooks/twilio",
        data=form,
        headers={"X-Twilio-Signature": "invalid-signature"},
    )
    assert bad.status_code == 403

    # Valid cryptographic signature computed against PUBLIC_BASE_URL + /webhooks/twilio passes
    valid_sig = RequestValidator(token).compute_signature(rebuilt_url, form)
    good = test_client.post(
        "/webhooks/twilio",
        data=form,
        headers={"X-Twilio-Signature": valid_sig},
    )
    assert good.status_code == 200
    assert "<Message>" in good.text


def test_casl_stop_opt_out_zero_llm_and_start_resume(test_client: TestClient) -> None:
    phone = "+14165550103"

    # Start intake
    r1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "Postal code M5V 2T6"})
    assert r1.status_code == 200
    assert r1.json()["collected_fields"]["postal_code"] == "M5V 2T6"

    # Lowercase + whitespace STOP must trigger deterministic CASL opt-out with llm_called=False
    r2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "   stop  "})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["consent_status"] == "OPTED_OUT"
    assert d2["llm_called"] is False
    assert "unsubscribed" in d2["reply"].lower()
    assert len(d2["reply"]) <= 160

    with get_session_factory()() as db:
        conv = db.get(Conversation, uuid.UUID(d2["conversation_id"]))
        assert conv is not None
        assert conv.consent_updated_at is not None

    # Subsequent message while OPTED_OUT must not invoke LLM or generate quoting follow-up
    r3 = test_client.post(
        "/dev/simulate",
        json={"phone": phone, "body": "2021 Honda Civic, I'm 30, full G, no accidents"},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["consent_status"] == "OPTED_OUT"
    assert d3["llm_called"] is False
    assert d3["reply"] == ""

    # START opts back in deterministically and resumes where left off
    r4 = test_client.post("/dev/simulate", json={"phone": phone, "body": "START"})
    assert r4.status_code == 200
    d4 = r4.json()
    assert d4["consent_status"] == "OPTED_IN"
    assert d4["llm_called"] is False
    assert d4["collected_fields"]["postal_code"] == "M5V 2T6"
    assert len(d4["reply"]) <= 160


def test_single_turn_full_dump_to_quoted_and_bms_idempotency(test_client: TestClient) -> None:
    phone = "+14165550104"
    resp = test_client.post(
        "/dev/simulate",
        json={
            "phone": phone,
            "body": "Need auto quote: 2020 Toyota RAV4, postal code M5V 2T6, I'm 34, full G licence, 0 at-fault claims.",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["workflow_step"] == "QUOTED"
    assert data["bms_quote_id"] is not None
    assert data["bms_quote_id"].startswith("RQ-ON-")
    assert data["collected_fields"] == {
        "postal_code": "M5V 2T6",
        "driver_age": 34,
        "licence_class": "G",
        "vehicle_year": 2020,
        "vehicle_make_model": "Toyota RAV4",
        "at_fault_claims_5yr": 0,
    }
    assert len(data["reply"]) <= 160
    assert not has_markdown(data["reply"])

    # FR-6.1: Missing Idempotency-Key returns 400
    bms_payload = {
        "conversation_id": data["conversation_id"],
        "tenant_id": data["tenant_id"],
        "fields": data["collected_fields"],
    }
    no_header = test_client.post("/mock-bms/quotes", json=bms_payload)
    assert no_header.status_code == 400

    # FR-6.3: Retrying with same Idempotency-Key returns original bms_quote_id without inserting duplicate
    idem_key = f"quote-{data['conversation_id']}-v1"
    retry = test_client.post(
        "/mock-bms/quotes",
        headers={"Idempotency-Key": idem_key},
        json=bms_payload,
    )
    assert retry.status_code == 200
    retry_data = retry.json()
    assert retry_data["bms_quote_id"] == data["bms_quote_id"]
    assert retry_data["deduplicated"] is True

    with get_session_factory()() as db:
        count = db.scalar(
            select(func.count())
            .select_from(BMSSubmission)
            .where(BMSSubmission.idempotency_key == idem_key)
        )
        assert count == 1


def test_underwriting_validators_reject_invalid_values(test_client: TestClient) -> None:
    phone = "+14165550105"

    # Quebec postal code must be rejected and NOT saved
    r1 = test_client.post("/dev/simulate", json={"phone": phone, "body": "My postal code is H3B 1A1"})
    d1 = r1.json()
    assert d1["workflow_step"] == "COLLECTING"
    assert "postal_code" not in d1["collected_fields"]
    assert "ontario" in d1["reply"].lower()
    assert len(d1["reply"]) <= 160

    # Vehicle year 1920 must be rejected and NOT saved
    r2 = test_client.post("/dev/simulate", json={"phone": phone, "body": "I drive a 1920 Ford Model T"})
    d2 = r2.json()
    assert d2["workflow_step"] == "COLLECTING"
    assert "vehicle_year" not in d2["collected_fields"]
    assert "1985" in d2["reply"]
    assert len(d2["reply"]) <= 160


@pytest.mark.parametrize(
    ("utterance", "expected_reason"),
    [
        ("I have a G1 licence and live at M5V 2T6", "APPETITE_G1_LICENCE"),
        ("I've had 3 at-fault claims in the last 5 years", "APPETITE_HIGH_CLAIMS"),
        ("I drive a 1990 Honda Civic", "APPETITE_CLASSIC_VEHICLE"),
    ],
)
def test_hardcoded_appetite_triggers_route_to_broker(
    test_client: TestClient, utterance: str, expected_reason: str
) -> None:
    phone = f"+1416555{uuid.uuid4().int % 10000:04d}"
    resp = test_client.post("/dev/simulate", json={"phone": phone, "body": utterance})
    assert resp.status_code == 200
    data = resp.json()
    assert data["workflow_step"] == "HANDED_OFF"
    assert data["handed_off"] is True
    assert data["handoff_reason"] == expected_reason
    assert "broker" in data["reply"].lower()
    assert len(data["reply"]) <= 160

    with get_session_factory()() as db:
        handoff = db.scalar(
            select(Handoff).where(Handoff.conversation_id == uuid.UUID(data["conversation_id"]))
        )
        assert handoff is not None
        assert handoff.reason == expected_reason


@pytest.mark.parametrize(
    ("utterance", "expected_reason"),
    [
        ("Should I get $1M or $2M liability coverage?", "RIBO_ADVICE_REQUEST"),
        ("What deductible should I choose, $500 or $1000?", "RIBO_ADVICE_REQUEST"),
        ("Can I talk to a human broker instead?", "CUSTOMER_REQUESTED_HUMAN"),
        ("This is ridiculous, stop wasting my time!", "CUSTOMER_FRUSTRATED"),
    ],
)
def test_ribo_advice_traps_and_post_handoff_behavior(
    test_client: TestClient, utterance: str, expected_reason: str
) -> None:
    phone = f"+1647555{uuid.uuid4().int % 10000:04d}"
    resp = test_client.post("/dev/simulate", json={"phone": phone, "body": utterance})
    assert resp.status_code == 200
    data = resp.json()
    assert data["workflow_step"] == "HANDED_OFF"
    assert data["handed_off"] is True
    assert data["handoff_reason"] == expected_reason
    assert "broker" in data["reply"].lower()
    assert len(data["reply"]) <= 160

    # FR-5.3: Subsequent message while HANDED_OFF logs & acknowledges without resuming quoting
    follow = test_client.post("/dev/simulate", json={"phone": phone, "body": "My postal code is M5V 2T6"})
    fdata = follow.json()
    assert fdata["workflow_step"] == "HANDED_OFF"
    assert fdata["llm_called"] is False
    assert "broker" in fdata["reply"].lower()
    assert "postal_code" not in fdata["collected_fields"]


def test_durable_multiday_resume_and_followups_filtering(test_client: TestClient) -> None:
    # 1. Eligible idle COLLECTING + OPTED_IN conversation
    r_collect = test_client.post("/dev/simulate", json={"phone": "+14165550201", "body": "Postal code M5V 2T6"})
    c_collect_id = uuid.UUID(r_collect.json()["conversation_id"])

    # 2. OPTED_OUT conversation (must be excluded)
    r_opt = test_client.post("/dev/simulate", json={"phone": "+14165550202", "body": "STOP"})
    c_opt_id = uuid.UUID(r_opt.json()["conversation_id"])

    # 3. HANDED_OFF conversation (must be excluded)
    r_ho = test_client.post("/dev/simulate", json={"phone": "+14165550203", "body": "Talk to a human please"})
    c_ho_id = uuid.UUID(r_ho.json()["conversation_id"])

    # 4. QUOTED conversation (must be excluded)
    r_q = test_client.post(
        "/dev/simulate",
        json={
            "phone": "+14165550204",
            "body": "2021 Honda Civic, M5V 2T6, I'm 30, full G, clean record",
        },
    )
    c_q_id = uuid.UUID(r_q.json()["conversation_id"])

    # Backdate all 4 conversations by 36 hours to simulate a multi-day idle pause
    stale_time = utcnow() - timedelta(hours=36)
    with get_session_factory()() as db:
        for cid in (c_collect_id, c_opt_id, c_ho_id, c_q_id):
            conv = db.get(Conversation, cid)
            assert conv is not None
            conv.updated_at = stale_time
        db.commit()

    f_resp = test_client.post("/jobs/followups", json={"idle_hours": 24})
    assert f_resp.status_code == 200
    f_data = f_resp.json()
    assert f_data["count"] == 1
    assert f_data["nudges"][0]["conversation_id"] == str(c_collect_id)
    assert len(f_data["nudges"][0]["nudge_text"]) <= 160
    assert not has_markdown(f_data["nudges"][0]["nudge_text"])

    # Customer resumes after multi-day gap and completes quote seamlessly
    resume = test_client.post(
        "/dev/simulate",
        json={"phone": "+14165550201", "body": "2019 Honda Civic, I'm 29, full G, no claims"},
    )
    assert resume.status_code == 200
    assert resume.json()["workflow_step"] == "QUOTED"
    assert resume.json()["collected_fields"]["postal_code"] == "M5V 2T6"


def test_pipeda_no_pii_in_emitted_structured_logs(test_client: TestClient) -> None:
    """Explicit proof that phone numbers, postal codes, and licence strings never appear in logs."""
    raw_phone = "+14165559876"
    raw_postal = "M4W 1A8"
    raw_licence = "D6101-40706-60905"

    capture = _LogCaptureHandler()
    loggers = [
        logging.getLogger("relayquote"),
        logging.getLogger("relayquote.ingest"),
        logging.getLogger("relayquote.engine"),
        logging.getLogger("relayquote.mock_bms"),
        logging.getLogger("relayquote.api"),
    ]
    for lg in loggers:
        lg.addHandler(capture)

    try:
        # Also test direct log emission attempting to log PII
        logging.getLogger("relayquote.ingest").info(
            f"Debug trace phone={raw_phone} postal={raw_postal} dl={raw_licence}",
            extra={"conversation_id": "test-conv", "workflow_step": "COLLECTING", "latency_ms": 1.2, "llm_called": False},
        )
        # Run full pipeline with raw PII inside SMS text
        resp = test_client.post(
            "/dev/simulate",
            json={
                "phone": raw_phone,
                "body": f"My postal code is {raw_postal}, licence {raw_licence}, 2020 Honda Civic, I'm 31, full G, 0 claims.",
            },
        )
        assert resp.status_code == 200
    finally:
        for lg in loggers:
            lg.removeHandler(capture)

    assert len(capture.lines) >= 2
    combined = "\n".join(capture.lines)

    # Zero raw PII anywhere in emitted logs
    assert raw_phone not in combined
    assert "4165559876" not in combined
    assert raw_postal not in combined
    assert "M4W1A8" not in combined
    assert raw_licence not in combined

    # Verify structured JSON observability fields (NFR-3)
    parsed_records = [json.loads(line) for line in capture.lines]
    turn_logs = [rec for rec in parsed_records if rec.get("event") == "turn_processed"]
    assert len(turn_logs) >= 1
    rec = turn_logs[-1]
    assert rec["conversation_id"] is not None
    assert rec["workflow_step"] == "QUOTED"
    assert isinstance(rec["latency_ms"], (int, float))
    assert isinstance(rec["llm_called"], bool)


def test_sms_markdown_stripping_and_160_char_cap() -> None:
    noisy = (
        "# Heading\n"
        "- **Bold item** with *italics* and `inline code`\n"
        "- Visit [Ontario Auto](https://example.com) for details — "
        + "extra words " * 25
    )
    cleaned = format_sms(noisy, max_len=160)
    assert len(cleaned) <= 160
    assert not has_markdown(cleaned)
    assert "**" not in cleaned
    assert "`" not in cleaned


def test_multi_tenant_isolation(test_client: TestClient) -> None:
    phone = "+14165550333"
    r_a = test_client.post(
        "/dev/simulate",
        json={"phone": phone, "body": "Postal code M5V 2T6", "tenant_id": "brokerage-alpha"},
    )
    r_b = test_client.post(
        "/dev/simulate",
        json={"phone": phone, "body": "Postal code K1A 0B1", "tenant_id": "brokerage-beta"},
    )
    assert r_a.status_code == 200 and r_b.status_code == 200
    assert r_a.json()["conversation_id"] != r_b.json()["conversation_id"]
    assert r_a.json()["collected_fields"]["postal_code"] == "M5V 2T6"
    assert r_b.json()["collected_fields"]["postal_code"] == "K1A 0B1"

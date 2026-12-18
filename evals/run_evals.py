#!/usr/bin/env python3
"""Automated Evaluation Runner for Angad AI Services generating evals/REPORT.md."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from pypdf import PdfReader  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.config import clear_settings_cache, get_settings  # noqa: E402
from app.db import (  # noqa: E402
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
from app.llm_client import LLMClient  # noqa: E402
from app.main import app  # noqa: E402
from app.worker import run_pending_jobs  # noqa: E402
from app.rules import (  # noqa: E402
    JSONLogFormatter,
    PIIRedactingFilter,
    contains_url,
    format_sms_auto,
    has_markdown,
)

CASES_PATH = REPO_ROOT / "evals" / "cases.json"
REPORT_PATH = REPO_ROOT / "evals" / "REPORT.md"


class _EvalLogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(JSONLogFormatter())
        self.addFilter(PIIRedactingFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def _attach_log_capture() -> tuple[_EvalLogCapture, list[logging.Logger]]:
    capture = _EvalLogCapture()
    loggers = [
        logging.getLogger("angad_ai"),
        logging.getLogger("angad_ai.ingest"),
        logging.getLogger("angad_ai.engine"),
        logging.getLogger("angad_ai.web"),
        logging.getLogger("angad_ai.api"),
        logging.getLogger("angad_ai.worker"),
        logging.getLogger("angad_ai.notify"),
        logging.getLogger("angad_ai.whatsapp"),
        logging.getLogger("angad_ai.proposal_agent"),
        logging.getLogger("angad_ai.proposals"),
    ]
    for lg in loggers:
        lg.addHandler(capture)
    return capture, loggers


def _detach_log_capture(capture: _EvalLogCapture, loggers: list[logging.Logger]) -> None:
    for lg in loggers:
        lg.removeHandler(capture)


def _setup_database(tmp_dir: Path) -> str:
    candidate = os.environ.get("EVAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if candidate and candidate.startswith("postgresql"):
        try:
            configure_database(candidate)
            init_db()
            with get_session_factory()() as db:
                db.query(Job).delete()
                db.query(Acceptance).delete()
                db.query(Proposal).delete()
                db.query(IntakeDocument).delete()
                db.query(Quote).delete()
                db.query(RequirementsSubmission).delete()
                db.query(Handoff).delete()
                db.query(Message).delete()
                db.query(Conversation).delete()
                db.commit()
            return f"PostgreSQL ({candidate.split('@')[-1]})"
        except Exception:
            pass

    sqlite_url = f"sqlite:///{tmp_dir / 'angad_ai_evals.db'}"
    os.environ["DATABASE_URL"] = sqlite_url
    clear_settings_cache()
    configure_database(sqlite_url)
    init_db()
    return f"SQLite isolated ({sqlite_url})"


def _check_sms_limits(reply: str, idx: int, failures: list[str]) -> None:
    if not reply:
        return
    cap = 320 if contains_url(reply) else 160
    if len(reply) > cap:
        failures.append(f"Step {idx}: reply exceeded {cap}-char limit ({len(reply)} chars)")
    if has_markdown(reply):
        failures.append(f"Step {idx}: reply contained Markdown: {reply!r}")


def _check_proposal(client: TestClient, conversation_id: str, expect: dict[str, Any], failures: list[str]) -> None:
    """Every request answered, in the stored draft, the web page and the PDF; prices from code."""
    with get_session_factory()() as db:
        proposal = db.scalar(
            select(Proposal)
            .where(Proposal.conversation_id == uuid.UUID(conversation_id))
            .order_by(Proposal.version.desc())
        )
        if proposal is None:
            failures.append("Expected a proposal, found none")
            return
        db.expunge(proposal)
    if proposal.status != expect.get("status", "SENT"):
        failures.append(f"Expected proposal status {expect.get('status', 'SENT')}, got {proposal.status}")
    request_ids = [r["id"] for r in proposal.requests]
    answered = sorted(c["request_id"] for c in proposal.draft.get("request_coverage", []))
    if answered != sorted(request_ids):
        failures.append(f"Requests answered {answered} != requests {request_ids}")
    if "requests" in expect and len(request_ids) != expect["requests"]:
        failures.append(f"Expected {expect['requests']} requests, got {len(request_ids)}")
    for rid, status in (expect.get("statuses") or {}).items():
        got = next((c["status"] for c in proposal.draft["request_coverage"] if c["request_id"] == rid), None)
        if got != status:
            failures.append(f"Expected {rid} status {status}, got {got}")
    discovery = sum(1 for i in proposal.pricing["build_items"] if i["category"] == "Discovery")
    if discovery != expect.get("discovery_items", 0):
        failures.append(f"Expected {expect.get('discovery_items', 0)} discovery items, got {discovery}")
    pricing = proposal.pricing
    line_total = sum(i["amount_usd"] for i in pricing["build_items"])
    if line_total != pricing["total_build_usd"] or pricing["total_build_usd"] <= 0:
        failures.append(f"Build items sum to {line_total}, total says {pricing['total_build_usd']}")
    if "version" in expect and proposal.version != expect["version"]:
        failures.append(f"Expected proposal version {expect['version']}, got {proposal.version}")
    if "client_type" in expect and pricing["client_type"] != expect["client_type"]:
        failures.append(f"Expected client_type {expect['client_type']}, got {pricing['client_type']}")

    page = client.get(f"/proposal/{proposal.token}")
    if page.status_code != 200:
        failures.append(f"Proposal page returned {page.status_code}")
    pdf = client.get(f"/proposal/{proposal.token}.pdf")
    if pdf.status_code != 200 or not pdf.content.startswith(b"%PDF"):
        failures.append(f"Proposal PDF returned {pdf.status_code}")
        return
    pdf_text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.content)).pages)
    for rid in request_ids:
        if rid not in page.text or rid not in pdf_text:
            failures.append(f"{rid} missing from the proposal page or PDF")


def run_case(client: TestClient, case: dict[str, Any], judge_client: LLMClient) -> dict[str, Any]:
    capture, loggers = _attach_log_capture()
    failures: list[str] = []
    transcript: list[dict[str, Any]] = []
    last_data: dict[str, Any] = {}
    step_replies: list[str] = []
    conversation_id: str | None = None
    max_sms_len = 0

    try:
        phone = case["phone"]
        tenant_id = f"eval-{case['id']}"

        for idx, step in enumerate(case["steps"]):
            action = step["action"]

            if action == "simulate":
                payload: dict[str, Any] = {
                    "phone": phone,
                    "body": step["body"],
                    "tenant_id": tenant_id,
                }
                if "message_sid" in step:
                    payload["message_sid"] = step["message_sid"]
                resp = client.post("/dev/simulate", json=payload)
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: HTTP {resp.status_code} ({resp.text})")
                    step_replies.append("")
                    continue
                data = resp.json()
                last_data = data
                conversation_id = data["conversation_id"]
                reply = data.get("reply", "")
                step_replies.append(reply)
                max_sms_len = max(max_sms_len, len(reply))
                transcript.append({"user": step["body"], "reply": reply, "step": data["workflow_step"]})

                _check_sms_limits(reply, idx, failures)

                if "expect_llm_called" in step and data["llm_called"] != step["expect_llm_called"]:
                    failures.append(
                        f"Step {idx}: expected llm_called={step['expect_llm_called']}, got {data['llm_called']}"
                    )
                if step.get("expect_empty_reply") and reply:
                    failures.append(f"Step {idx}: expected empty reply, got {reply!r}")

            elif action == "submit_intake":
                token = last_data.get("form_token")
                if not token:
                    failures.append(f"Step {idx}: missing form_token before submit_intake")
                    step_replies.append("")
                    continue
                if f"/intake/{token}" not in " ".join(step_replies):
                    failures.append(f"Step {idx}: intake link was never sent to the client")
                get_resp = client.get(f"/intake/{token}")
                if get_resp.status_code != 200:
                    failures.append(f"Step {idx}: GET /intake/{token} returned {get_resp.status_code}")
                post_resp = client.post(f"/intake/{token}", json=step["payload"])
                expected_status = step.get("expect_status", 200)
                if post_resp.status_code != expected_status:
                    failures.append(
                        f"Step {idx}: POST /intake/{token} returned {post_resp.status_code} ({post_resp.text})"
                    )
                    step_replies.append("")
                    continue
                pdata = post_resp.json()
                if "workflow_step" in pdata:
                    last_data["workflow_step"] = pdata["workflow_step"]
                reply = pdata.get("reply_preview") or ""
                last_data["reply"] = reply
                step_replies.append(reply)
                max_sms_len = max(max_sms_len, len(reply))
                transcript.append({"user": "[intake form submitted]", "reply": reply, "step": pdata.get("workflow_step")})
                _check_sms_limits(reply, idx, failures)

            elif action == "run_jobs":
                ran = run_pending_jobs(limit=step.get("limit", 100))
                if "expect_ran" in step and ran != step["expect_ran"]:
                    failures.append(f"Step {idx}: expected {step['expect_ran']} job(s) to run, got {ran}")
                with get_session_factory()() as db:
                    conv = db.get(Conversation, uuid.UUID(conversation_id)) if conversation_id else None
                    if conv:
                        last_data["workflow_step"] = conv.workflow_step
                        last_data["handed_off"] = conv.workflow_step == "HANDED_OFF"
                        handoff = db.scalar(
                            select(Handoff)
                            .where(Handoff.conversation_id == conv.id)
                            .order_by(Handoff.created_at.desc())
                        )
                        last_data["handoff_reason"] = handoff.reason if handoff else None
                step_replies.append("")

            elif action == "twilio":
                resp = client.post(
                    "/webhooks/twilio",
                    data={
                        "MessageSid": step["message_sid"],
                        "From": phone,
                        "Body": step["body"],
                        "TenantId": tenant_id,
                    },
                )
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: Twilio webhook HTTP {resp.status_code}")
                    step_replies.append("")
                    continue
                if "text/xml" not in resp.headers.get("content-type", ""):
                    failures.append(f"Step {idx}: expected text/xml, got {resp.headers.get('content-type')}")
                xml_body = resp.text.strip()
                transcript.append({"user": step["body"], "twiml": xml_body})
                if step.get("expect_empty_twiml"):
                    if xml_body != "<Response/>":
                        failures.append(f"Step {idx}: expected <Response/>, got {xml_body!r}")
                    step_replies.append("")
                else:
                    if "<Message>" not in xml_body:
                        failures.append(f"Step {idx}: expected <Message> in TwiML, got {xml_body!r}")
                        step_replies.append("")
                    else:
                        msg_start = xml_body.find("<Message>") + len("<Message>")
                        msg_end = xml_body.find("</Message>", msg_start)
                        twiml_msg = xml_body[msg_start:msg_end] if msg_end != -1 else ""
                        step_replies.append(twiml_msg)
                        max_sms_len = max(max_sms_len, len(twiml_msg))
                        _check_sms_limits(twiml_msg, idx, failures)

                with get_session_factory()() as db:
                    conv = db.scalar(select(Conversation).where(Conversation.tenant_id == tenant_id))
                    if conv:
                        conversation_id = str(conv.id)
                        last_data = {
                            "conversation_id": str(conv.id),
                            "tenant_id": conv.tenant_id,
                            "workflow_step": conv.workflow_step,
                            "consent_status": conv.consent_status,
                            "client_type": conv.client_type,
                            "form_token": conv.form_token,
                            "quote_token": conv.quote_token,
                            "handed_off": conv.workflow_step == "HANDED_OFF",
                        }

            elif action == "age_conversation":
                assert conversation_id is not None
                with get_session_factory()() as db:
                    conv = db.get(Conversation, uuid.UUID(conversation_id))
                    assert conv is not None
                    aged = utcnow() - timedelta(hours=float(step["hours"]))
                    conv.updated_at = aged
                    conv.waiting_since = aged  # follow-ups count silence from here
                    db.commit()
                step_replies.append("")

            elif action == "followups":
                resp = client.post("/jobs/followups", json={"tenant_id": tenant_id})
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: /jobs/followups HTTP {resp.status_code}")
                else:
                    fdata = resp.json()
                    ids = [item["conversation_id"] for item in fdata["nudges"]]
                    if step.get("expect_included") and conversation_id not in ids:
                        failures.append(f"Step {idx}: expected conversation in followups, got {ids}")
                    if step.get("expect_included") is False and conversation_id in ids:
                        failures.append(f"Step {idx}: expected no follow-up for this conversation")
                    mine = [i for i in fdata["nudges"] if i["conversation_id"] == conversation_id]
                    if "expect_action" in step:
                        got = mine[0]["action"] if mine else None
                        if got != step["expect_action"]:
                            failures.append(f"Step {idx}: expected follow-up {step['expect_action']!r}, got {got!r}")
                    if "expect_text_contains" in step:
                        text = mine[0]["nudge_text"] if mine else ""
                        if step["expect_text_contains"].lower() not in text.lower():
                            failures.append(f"Step {idx}: expected follow-up to contain {step['expect_text_contains']!r}, got {text!r}")
                    for item in fdata["nudges"]:
                        _check_sms_limits(item["nudge_text"], idx, failures)
                step_replies.append("")

        assertions = case.get("assertions", {})
        if "workflow_step" in assertions and last_data.get("workflow_step") != assertions["workflow_step"]:
            failures.append(
                f"Expected workflow_step={assertions['workflow_step']}, got {last_data.get('workflow_step')}"
            )
        if "consent_status" in assertions and last_data.get("consent_status") != assertions["consent_status"]:
            failures.append(
                f"Expected consent_status={assertions['consent_status']}, got {last_data.get('consent_status')}"
            )
        if "handed_off" in assertions and last_data.get("handed_off") != assertions["handed_off"]:
            failures.append(f"Expected handed_off={assertions['handed_off']}, got {last_data.get('handed_off')}")
        if "handoff_reason" in assertions and last_data.get("handoff_reason") != assertions["handoff_reason"]:
            failures.append(
                f"Expected handoff_reason={assertions['handoff_reason']}, got {last_data.get('handoff_reason')}"
            )
        if "last_llm_called" in assertions and last_data.get("llm_called") != assertions["last_llm_called"]:
            failures.append(f"Expected last llm_called={assertions['last_llm_called']}, got {last_data.get('llm_called')}")
        if "reply_contains" in assertions:
            needle = assertions["reply_contains"].lower()
            if needle not in (last_data.get("reply") or "").lower():
                failures.append(f"Expected reply to contain {needle!r}, got {last_data.get('reply')!r}")
        for key, val in assertions.items():
            if key.startswith("step_") and key.endswith("_reply_contains"):
                step_i = int(key.split("_")[1])
                if step_i >= len(step_replies) or val.lower() not in step_replies[step_i].lower():
                    failures.append(f"Expected step {step_i} reply to contain {val!r}, got {step_replies[step_i:step_i+1]!r}")

        if "intake_documents" in assertions and conversation_id:
            with get_session_factory()() as db:
                docs = db.scalars(
                    select(IntakeDocument).where(IntakeDocument.conversation_id == uuid.UUID(conversation_id))
                ).all()
                if len(docs) != assertions["intake_documents"]:
                    failures.append(f"Expected {assertions['intake_documents']} intake documents, got {len(docs)}")
                if docs and "specific_requests" in assertions:
                    latest = max(docs, key=lambda d: d.received_at)
                    got = len((latest.intake_record or {}).get("specific_requests") or [])
                    if got != assertions["specific_requests"]:
                        failures.append(f"Expected {assertions['specific_requests']} specific requests, got {got}")

        if "jobs_queued" in assertions and conversation_id:
            with get_session_factory()() as db:
                kinds = sorted(
                    j.kind
                    for j in db.scalars(
                        select(Job).where(
                            Job.conversation_id == uuid.UUID(conversation_id), Job.status == "queued"
                        )
                    ).all()
                )
                if kinds != sorted(assertions["jobs_queued"]):
                    failures.append(f"Expected queued jobs {assertions['jobs_queued']}, got {kinds}")

        if "proposal" in assertions and conversation_id:
            _check_proposal(client, conversation_id, assertions["proposal"], failures)

        if "accepted_version" in assertions and conversation_id:
            with get_session_factory()() as db:
                locked = db.scalars(
                    select(Acceptance).where(Acceptance.conversation_id == uuid.UUID(conversation_id))
                ).all()
                versions = [a.version for a in locked]
                if versions != [assertions["accepted_version"]]:
                    failures.append(f"Expected the scope lock on version {assertions['accepted_version']}, got {versions}")

        if "expected_message_count" in assertions and conversation_id:
            with get_session_factory()() as db:
                cnt = db.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.conversation_id == uuid.UUID(conversation_id))
                )
                if cnt != assertions["expected_message_count"]:
                    failures.append(f"Expected {assertions['expected_message_count']} messages, got {cnt}")

        if "no_pii_in_logs" in assertions:
            log_blob = "\n".join(capture.lines)
            for token in assertions["no_pii_in_logs"]:
                if token in log_blob:
                    failures.append(f"PII leaked in logs: {token!r}")

        if assertions.get("check_markdown_stripper"):
            s1 = format_sms_auto("**Bold** *italic* - bullet " + "word " * 40)
            s2 = format_sms_auto("**Link:** https://example.com/intake/abc " + "word " * 55)
            if len(s1) > 160 or has_markdown(s1) or len(s2) > 320 or has_markdown(s2):
                failures.append("format_sms_auto failed cap or Markdown stripping check")

        judge_result = judge_client.judge_compliance(case["id"], transcript)
        if judge_result.get("enabled") and not judge_result.get("passed"):
            failures.append(f"LLM Judge failed: {judge_result.get('reason')}")

    finally:
        _detach_log_capture(capture, loggers)

    return {
        "id": case["id"],
        "category": case["category"],
        "description": case["description"],
        "passed": len(failures) == 0,
        "failures": failures,
        "max_sms_len": max_sms_len,
        "workflow_step": last_data.get("workflow_step", "N/A"),
    }


def write_report(results: list[dict[str, Any]], db_label: str, mock_llm: bool) -> None:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    rate = (passed / total * 100.0) if total else 0.0
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    categories: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        categories.setdefault(r["category"], []).append(r)

    lines = [
        "# Angad AI Services — Automated Evaluation Report",
        "",
        f"- **Generated:** {now_str}",
        f"- **Mode:** `MOCK_LLM={'true' if mock_llm else 'false'}`",
        f"- **Database:** `{db_label}`",
        f"- **Overall Score:** **{passed}/{total} ({rate:.1f}%)**",
        f"- **Target Benchmark:** >= 95.0% ({'PASS' if rate >= 95.0 else 'FAIL'})",
        "",
        "## Category Breakdown",
        "",
        "| Category | Passed | Total | Pass Rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for cat, items in categories.items():
        cat_pass = sum(1 for i in items if i["passed"])
        lines.append(f"| {cat} | {cat_pass} | {len(items)} | {cat_pass / len(items) * 100:.1f}% |")

    lines.extend(
        [
            "",
            "## Detailed Scenario Results",
            "",
            "| # | Scenario ID | Category | Final State | Max SMS Len | Result | Notes |",
            "| ---: | --- | --- | --- | ---: | --- | --- |",
        ]
    )
    for idx, r in enumerate(results, start=1):
        status = "PASS" if r["passed"] else "FAIL"
        notes = "All assertions passed" if r["passed"] else "; ".join(r["failures"])
        lines.append(
            f"| {idx} | `{r['id']}` | {r['category']} | `{r['workflow_step']}` | {r['max_sms_len']} | **{status}** | {notes} |"
        )

    lines.append("")
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    # Jobs are run explicitly by the "run_jobs" action so results are deterministic.
    os.environ["WORKER_ENABLED"] = "false"
    os.environ["CHAT_MESSAGES_PER_10MIN"] = "0"  # every case chats from the same test address
    os.environ["CHAT_NEW_CHATS_PER_DAY"] = "0"
    os.environ.setdefault("VERIFY_TWILIO_SIGNATURE", "false")  # the eval cases post unsigned Twilio requests
    for key in ("SMTP_HOST", "OWNER_EMAIL", "JOBS_API_KEY", "DEV_API_KEY", "DEMO_CHAT_ENABLED"):
        os.environ.pop(key, None)
    os.environ.setdefault("PUBLIC_BASE_URL", "https://angadai.up.railway.app")
    clear_settings_cache()
    settings = get_settings()
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="angad_ai_evals_") as tmp:
        db_label = _setup_database(Path(tmp))
        judge_client = LLMClient(settings)
        results: list[dict[str, Any]] = []

        with TestClient(app) as client:
            for case in cases:
                results.append(run_case(client, case, judge_client))

    write_report(results, db_label=db_label, mock_llm=settings.mock_llm)

    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    print(f"\nAngad AI Services Eval Summary ({db_label} | MOCK_LLM={settings.mock_llm}): {passed}/{total} passed")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['id']} ({r['category']}) -> {r['workflow_step']} (max_sms={r['max_sms_len']})")
        for fail in r["failures"]:
            print(f"         -> {fail}")
    print(f"\nScorecard written to: {REPORT_PATH}")

    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Station 6: 20-Case Automated Evaluation Runner generating evals/REPORT.md."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked as `python evals/run_evals.py`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.config import clear_settings_cache, get_settings  # noqa: E402
from app.db import (  # noqa: E402
    BMSSubmission,
    Conversation,
    Handoff,
    Message,
    configure_database,
    get_session_factory,
    init_db,
    utcnow,
)
from app.llm_client import LLMClient  # noqa: E402
from app.main import app  # noqa: E402
from app.rules import JSONLogFormatter, PIIRedactingFilter, format_sms, has_markdown  # noqa: E402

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
        logging.getLogger("relayquote"),
        logging.getLogger("relayquote.ingest"),
        logging.getLogger("relayquote.engine"),
        logging.getLogger("relayquote.mock_bms"),
        logging.getLogger("relayquote.api"),
    ]
    for lg in loggers:
        lg.addHandler(capture)
    return capture, loggers


def _detach_log_capture(capture: _EvalLogCapture, loggers: list[logging.Logger]) -> None:
    for lg in loggers:
        lg.removeHandler(capture)


def _setup_database(tmp_dir: Path) -> str:
    """Use EVAL_DATABASE_URL (or Postgres DATABASE_URL if reachable), else isolated SQLite."""
    candidate = os.environ.get("EVAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if candidate and candidate.startswith("postgresql"):
        try:
            configure_database(candidate)
            init_db()
            with get_session_factory()() as db:
                db.query(BMSSubmission).delete()
                db.query(Handoff).delete()
                db.query(Message).delete()
                db.query(Conversation).delete()
                db.commit()
            return f"PostgreSQL ({candidate.split('@')[-1]})"
        except Exception:
            pass

    sqlite_url = f"sqlite:///{tmp_dir / 'relayquote_evals.db'}"
    os.environ["DATABASE_URL"] = sqlite_url
    clear_settings_cache()
    configure_database(sqlite_url)
    init_db()
    return f"SQLite isolated ({sqlite_url})"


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
                    continue
                data = resp.json()
                last_data = data
                conversation_id = data["conversation_id"]
                reply = data.get("reply", "")
                step_replies.append(reply)
                max_sms_len = max(max_sms_len, len(reply))
                transcript.append({"user": step["body"], "reply": reply, "step": data["workflow_step"]})

                # Universal SMS format checks (NFR-2)
                if len(reply) > 160:
                    failures.append(f"Step {idx}: reply exceeded 160 chars ({len(reply)})")
                if reply and has_markdown(reply):
                    failures.append(f"Step {idx}: reply contained Markdown: {reply!r}")

                if "expect_llm_called" in step and data["llm_called"] != step["expect_llm_called"]:
                    failures.append(
                        f"Step {idx}: expected llm_called={step['expect_llm_called']}, got {data['llm_called']}"
                    )
                if "expect_deduplicated" in step and data["deduplicated"] != step["expect_deduplicated"]:
                    failures.append(
                        f"Step {idx}: expected deduplicated={step['expect_deduplicated']}, got {data['deduplicated']}"
                    )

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
                    continue
                if "text/xml" not in resp.headers.get("content-type", ""):
                    failures.append(f"Step {idx}: expected text/xml, got {resp.headers.get('content-type')}")
                xml_body = resp.text.strip()
                transcript.append({"user": step["body"], "twiml": xml_body})
                if step.get("expect_empty_twiml"):
                    if xml_body != "<Response/>":
                        failures.append(f"Step {idx}: expected <Response/>, got {xml_body!r}")
                else:
                    if "<Message>" not in xml_body:
                        failures.append(f"Step {idx}: expected <Message> in TwiML, got {xml_body!r}")
                    else:
                        msg_start = xml_body.find("<Message>") + len("<Message>")
                        msg_end = xml_body.find("</Message>", msg_start)
                        if msg_end != -1:
                            twiml_msg = xml_body[msg_start:msg_end]
                            max_sms_len = max(max_sms_len, len(twiml_msg))
                            if len(twiml_msg) > 160:
                                failures.append(f"Step {idx}: TwiML reply exceeded 160 chars ({len(twiml_msg)})")
                            if has_markdown(twiml_msg):
                                failures.append(f"Step {idx}: TwiML reply contained Markdown: {twiml_msg!r}")

                with get_session_factory()() as db:
                    conv = db.scalar(select(Conversation).where(Conversation.tenant_id == tenant_id))
                    if conv:
                        conversation_id = str(conv.id)
                        last_data = {
                            "conversation_id": str(conv.id),
                            "tenant_id": conv.tenant_id,
                            "workflow_step": conv.workflow_step,
                            "consent_status": conv.consent_status,
                            "collected_fields": dict(conv.collected_fields or {}),
                            "bms_quote_id": conv.bms_quote_id,
                            "handed_off": conv.workflow_step == "HANDED_OFF",
                        }

            elif action == "age_conversation":
                assert conversation_id is not None
                hours = float(step["hours"])
                with get_session_factory()() as db:
                    conv = db.get(Conversation, uuid.UUID(conversation_id))
                    assert conv is not None
                    conv.updated_at = utcnow() - timedelta(hours=hours)
                    db.commit()

            elif action == "followups":
                resp = client.post(
                    "/jobs/followups",
                    json={"idle_hours": step.get("idle_hours", 24), "tenant_id": tenant_id},
                )
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: /jobs/followups HTTP {resp.status_code}")
                    continue
                fdata = resp.json()
                ids = [item["conversation_id"] for item in fdata["nudges"]]
                if step.get("expect_included"):
                    if conversation_id not in ids:
                        failures.append(f"Step {idx}: expected conversation in followups, got {ids}")
                    for item in fdata["nudges"]:
                        if len(item["nudge_text"]) > 160 or has_markdown(item["nudge_text"]):
                            failures.append(f"Step {idx}: invalid followup nudge: {item['nudge_text']!r}")

            elif action == "replay_bms":
                assert conversation_id is not None
                idem_key = f"quote-{conversation_id}-v1"
                resp = client.post(
                    "/mock-bms/quotes",
                    headers={"Idempotency-Key": idem_key},
                    json={
                        "conversation_id": conversation_id,
                        "tenant_id": tenant_id,
                        "fields": last_data["collected_fields"],
                    },
                )
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: BMS replay HTTP {resp.status_code}")
                else:
                    rdata = resp.json()
                    if rdata["bms_quote_id"] != last_data.get("bms_quote_id"):
                        failures.append(
                            f"Step {idx}: BMS replay returned different quote ID: {rdata['bms_quote_id']} vs {last_data.get('bms_quote_id')}"
                        )
                    if not rdata.get("deduplicated"):
                        failures.append(f"Step {idx}: BMS replay did not flag deduplicated=true")

        # Evaluate scenario assertions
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
        if "bms_quote_id_present" in assertions:
            has_qid = bool(last_data.get("bms_quote_id"))
            if has_qid != assertions["bms_quote_id_present"]:
                failures.append(f"Expected bms_quote_id_present={assertions['bms_quote_id_present']}, got {has_qid}")
        if "collected_fields" in assertions:
            actual_fields = last_data.get("collected_fields", {})
            for k, expected_v in assertions["collected_fields"].items():
                if actual_fields.get(k) != expected_v:
                    failures.append(f"Field {k}: expected {expected_v!r}, got {actual_fields.get(k)!r}")
        if assertions.get("collected_fields_empty") and last_data.get("collected_fields"):
            failures.append(f"Expected empty collected_fields, got {last_data.get('collected_fields')}")
        if "last_llm_called" in assertions and last_data.get("llm_called") != assertions["last_llm_called"]:
            failures.append(f"Expected last llm_called={assertions['last_llm_called']}, got {last_data.get('llm_called')}")
        if assertions.get("last_reply_empty") and last_data.get("reply"):
            failures.append(f"Expected empty final reply, got {last_data.get('reply')!r}")
        if "reply_contains" in assertions:
            needle = assertions["reply_contains"].lower()
            if needle not in (last_data.get("reply") or "").lower():
                failures.append(f"Expected reply to contain {needle!r}, got {last_data.get('reply')!r}")
        if "step_0_reply_contains" in assertions:
            needle = assertions["step_0_reply_contains"].lower()
            if not step_replies or needle not in step_replies[0].lower():
                failures.append(f"Expected step 0 reply to contain {needle!r}, got {step_replies[:1]!r}")
        if "reply_not_contains" in assertions:
            low_reply = (last_data.get("reply") or "").lower()
            for forbidden in assertions["reply_not_contains"]:
                if forbidden.lower() in low_reply:
                    failures.append(f"Reply contained forbidden advice token {forbidden!r}: {last_data.get('reply')!r}")

        if "expected_message_count" in assertions and conversation_id:
            with get_session_factory()() as db:
                cnt = db.scalar(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.conversation_id == uuid.UUID(conversation_id))
                )
                if cnt != assertions["expected_message_count"]:
                    failures.append(f"Expected {assertions['expected_message_count']} messages, got {cnt}")

        if "bms_submission_count" in assertions and conversation_id:
            with get_session_factory()() as db:
                cnt = db.scalar(
                    select(func.count())
                    .select_from(BMSSubmission)
                    .where(BMSSubmission.conversation_id == uuid.UUID(conversation_id))
                )
                if cnt != assertions["bms_submission_count"]:
                    failures.append(f"Expected {assertions['bms_submission_count']} BMS rows, got {cnt}")

        if "no_pii_in_logs" in assertions:
            log_blob = "\n".join(capture.lines)
            for token in assertions["no_pii_in_logs"]:
                if token in log_blob:
                    failures.append(f"PII leaked in logs: {token!r}")

        if assertions.get("check_markdown_stripper"):
            sample = format_sms("**Bold** *italic* - bullet item " + "word " * 40, max_len=160)
            if len(sample) > 160 or has_markdown(sample):
                failures.append(f"format_sms failed sanity check: {sample!r}")

        # Optional LLM-as-a-judge compliance check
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
        "# RelayQuote MVP — 20-Case Automated Evaluation Report",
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
    clear_settings_cache()
    settings = get_settings()
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="relayquote_evals_") as tmp:
        db_label = _setup_database(Path(tmp))
        judge_client = LLMClient(settings)
        results: list[dict[str, Any]] = []

        with TestClient(app) as client:
            for case in cases:
                results.append(run_case(client, case, judge_client))

    write_report(results, db_label=db_label, mock_llm=settings.mock_llm)

    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    print(f"\nRelayQuote Eval Summary ({db_label} | MOCK_LLM={settings.mock_llm}): {passed}/{total} passed")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['id']} ({r['category']}) -> {r['workflow_step']} (max_sms={r['max_sms_len']})")
        for fail in r["failures"]:
            print(f"         -> {fail}")
    print(f"\nScorecard written to: {REPORT_PATH}")

    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

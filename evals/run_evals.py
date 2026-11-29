#!/usr/bin/env python3
"""Automated Evaluation Runner for Angad AI Services generating evals/REPORT.md."""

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

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.config import clear_settings_cache, get_settings  # noqa: E402
from app.db import (  # noqa: E402
    Conversation,
    Handoff,
    Message,
    Quote,
    RequirementsSubmission,
    configure_database,
    get_session_factory,
    init_db,
    utcnow,
)
from app.llm_client import LLMClient  # noqa: E402
from app.main import app  # noqa: E402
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


def run_case(client: TestClient, case: dict[str, Any], judge_client: LLMClient) -> dict[str, Any]:
    capture, loggers = _attach_log_capture()
    failures: list[str] = []
    transcript: list[dict[str, Any]] = []
    last_data: dict[str, Any] = {}
    quote_data: dict[str, Any] = {}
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

            elif action == "submit_form":
                token = last_data.get("form_token")
                if not token:
                    failures.append(f"Step {idx}: missing form_token before submit_form")
                    step_replies.append("")
                    continue
                ctype = step["client_type"]
                seg = "individual" if ctype == "individual" else "org"
                get_resp = client.get(f"/req/{seg}/{token}")
                if get_resp.status_code != 200:
                    failures.append(f"Step {idx}: GET /req/{seg}/{token} returned {get_resp.status_code}")
                post_resp = client.post(f"/req/{seg}/{token}", json=step["payload"])
                if post_resp.status_code != 200:
                    failures.append(f"Step {idx}: POST /req/{seg}/{token} returned {post_resp.status_code} ({post_resp.text})")
                else:
                    pdata = post_resp.json()
                    last_data["workflow_step"] = pdata["workflow_step"]
                step_replies.append("")

            elif action == "fetch_quote":
                qtoken = last_data.get("quote_token")
                if not qtoken:
                    failures.append(f"Step {idx}: missing quote_token before fetch_quote")
                    step_replies.append("")
                    continue
                h_resp = client.get(f"/quote/{qtoken}")
                if h_resp.status_code != 200:
                    failures.append(f"Step {idx}: GET /quote/{qtoken} returned {h_resp.status_code}")
                j_resp = client.get(f"/quote/{qtoken}.json")
                if j_resp.status_code != 200:
                    failures.append(f"Step {idx}: GET /quote/{qtoken}.json returned {j_resp.status_code}")
                else:
                    quote_data = j_resp.json()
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
                    conv.updated_at = utcnow() - timedelta(hours=float(step["hours"]))
                    db.commit()
                step_replies.append("")

            elif action == "followups":
                resp = client.post(
                    "/jobs/followups",
                    json={"idle_hours": step.get("idle_hours", 24), "tenant_id": tenant_id},
                )
                if resp.status_code != 200:
                    failures.append(f"Step {idx}: /jobs/followups HTTP {resp.status_code}")
                else:
                    fdata = resp.json()
                    ids = [item["conversation_id"] for item in fdata["nudges"]]
                    if step.get("expect_included") and conversation_id not in ids:
                        failures.append(f"Step {idx}: expected conversation in followups, got {ids}")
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
        if "client_type" in assertions and last_data.get("client_type") != assertions["client_type"]:
            failures.append(
                f"Expected client_type={assertions['client_type']}, got {last_data.get('client_type')}"
            )
        if "handed_off" in assertions and last_data.get("handed_off") != assertions["handed_off"]:
            failures.append(f"Expected handed_off={assertions['handed_off']}, got {last_data.get('handed_off')}")
        if "handoff_reason" in assertions and last_data.get("handoff_reason") != assertions["handoff_reason"]:
            failures.append(
                f"Expected handoff_reason={assertions['handoff_reason']}, got {last_data.get('handoff_reason')}"
            )
        if "quote_present" in assertions:
            has_q = bool(last_data.get("quote_token"))
            if has_q != assertions["quote_present"]:
                failures.append(f"Expected quote_present={assertions['quote_present']}, got {has_q}")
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

        if "quote_retainer_usd" in assertions:
            if quote_data.get("monthly_retainer_usd") != assertions["quote_retainer_usd"]:
                failures.append(
                    f"Expected quote retainer {assertions['quote_retainer_usd']}, got {quote_data.get('monthly_retainer_usd')}"
                )
        if "quote_hosting_mode" in assertions:
            got_hm = (quote_data.get("sizing_params") or {}).get("hosting_mode")
            if got_hm != assertions["quote_hosting_mode"]:
                failures.append(f"Expected hosting_mode={assertions['quote_hosting_mode']}, got {got_hm}")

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
            s2 = format_sms_auto("**Link:** https://example.com/quote/abc " + "word " * 55)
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
    os.environ.setdefault("PUBLIC_BASE_URL", "https://angadai.up.railway.app")
    os.environ.setdefault("BACKGROUND_URL", "https://angadai.example.com/about")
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

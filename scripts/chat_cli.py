#!/usr/bin/env python3
"""Interactive terminal chat simulator for the Angad AI Services intake flow."""

from __future__ import annotations

import argparse
import os
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _print_banner(mode: str, phone: str, tenant_id: str) -> None:
    print("=" * 72)
    print("  Angad AI Services — Interactive Intake Simulator")
    print(f"  Mode: {mode} | Phone: {phone} | Tenant: {tenant_id}")
    print("  Commands:")
    print("    :submit       Submit a sample intake form for the active form_token")
    print("    :jobs         Run queued background jobs now (in-process mode only)")
    print("    :retry        Resend last MessageSid (test deduplication)")
    print("    :followups    Run POST /jobs/followups sweep")
    print("    :phone <num>  Switch simulated phone number")
    print("    :quit         Exit")
    print("=" * 72)


def _render_response(data: dict[str, Any]) -> None:
    reply = data.get("reply") or ""
    step = data.get("workflow_step")
    consent = data.get("consent_status")
    dedup = data.get("deduplicated")
    llm_called = data.get("llm_called")
    form_url = data.get("form_url")
    handoff_reason = data.get("handoff_reason")

    cap = 320 if ("http://" in reply or "https://" in reply) else 160
    if dedup:
        print("\n[Angad AI] <Response/> (duplicate MessageSid dropped)")
    elif not reply:
        print("\n[Angad AI] <Response/> (suppressed — no outbound SMS)")
    else:
        print(f"\n[Angad AI] ({len(reply)}/{cap} chars): {reply}")

    meta = [f"step={step}", f"consent={consent}", f"llm_called={llm_called}"]
    if handoff_reason:
        meta.append(f"handoff_reason={handoff_reason}")
    print("  Status:", " | ".join(meta))
    if form_url:
        print(f"  Form URL:  {form_url}  (tip: type :submit to post a sample form)")
    print()


def _sample_payload() -> dict[str, Any]:
    return {
        "business_name": "Northwind Bakery",
        "business_description": "Two-location bakery and cafe with online pre-orders",
        "workflows": "Custom cake orders over phone and email, weekly supplier ordering",
        "pain_points": "Orders get lost in the inbox and staff retype them into a spreadsheet",
        "team_size": 9,
        "systems_used": "Gmail, Square, Google Sheets",
        "monthly_volume": "About 600 orders a month",
        "timeline": "6 weeks",
        "specific_requests": "WhatsApp order-taking assistant\nDaily order summary emailed to the manager",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive Angad AI Services SMS CLI simulator")
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000",
        help="Running API base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--in-process",
        action="store_true",
        help="Run directly against FastAPI in-process using local SQLite",
    )
    parser.add_argument("--phone", default="+14165550199", help="Simulated customer phone number")
    parser.add_argument("--tenant", default="angad-ai-services", help="Tenant ID")
    args = parser.parse_args()

    phone = args.phone
    tenant_id = args.tenant
    last_payload: Optional[dict[str, Any]] = None
    last_response: dict[str, Any] = {}

    if args.in_process:
        from fastapi.testclient import TestClient

        os.environ.setdefault("WORKER_ENABLED", "false")
        from app.db import configure_database, init_db
        from app.main import app

        configure_database("sqlite:///./angad_ai_cli.db")
        init_db()
        client: Any = TestClient(app)
        mode_label = "in-process (sqlite:///./angad_ai_cli.db)"
    else:
        api_key = os.environ.get("JOBS_API_KEY") or os.environ.get("DEV_API_KEY") or ""
        client = httpx.Client(
            base_url=args.url.rstrip("/"),
            timeout=20.0,
            headers={"X-Api-Key": api_key} if api_key else None,
        )
        mode_label = f"HTTP ({args.url})"

    _print_banner(mode_label, phone, tenant_id)

    try:
        while True:
            try:
                raw = input(f"SMS ({phone})> ")
            except (EOFError, KeyboardInterrupt):
                print("\nBye!")
                break

            cmd = raw.strip()
            if not cmd:
                continue
            if cmd in {":quit", ":exit", ":q"}:
                print("Bye!")
                break
            if cmd.startswith(":phone "):
                phone = cmd.split(" ", 1)[1].strip()
                last_response = {}
                print(f"Switched active phone to {phone}\n")
                continue
            if cmd == ":followups":
                resp = client.post("/jobs/followups", json={"idle_hours": 0, "tenant_id": tenant_id})
                resp.raise_for_status()
                print("\n[Follow-ups]", json.dumps(resp.json(), indent=2), "\n")
                continue
            if cmd == ":retry":
                if not last_payload:
                    print("No previous message to retry.\n")
                    continue
                resp = client.post("/dev/simulate", json=last_payload)
                resp.raise_for_status()
                last_response = resp.json()
                _render_response(last_response)
                continue
            if cmd == ":submit":
                token = last_response.get("form_token")
                if not token:
                    print("No active form_token yet. Send 'Hello' first.\n")
                    continue
                resp = client.post(f"/intake/{token}", json=_sample_payload())
                print(f"\n[Intake submitted -> /intake/{token}] HTTP {resp.status_code}")
                print(json.dumps(resp.json(), indent=2))
                print("Tip: text DONE to see the latest reply, or :jobs to run the proposal job.\n")
                continue
            if cmd == ":jobs":
                if not args.in_process:
                    print("The server's own worker runs jobs; :jobs only works with --in-process.\n")
                    continue
                from app.worker import run_pending_jobs

                print(f"\n[Jobs] ran {run_pending_jobs()} job(s). Text DONE to see the latest reply.\n")
                continue

            payload = {
                "phone": phone,
                "body": raw,
                "message_sid": f"CLI-{uuid.uuid4().hex[:12]}",
                "tenant_id": tenant_id,
            }
            last_payload = payload
            try:
                resp = client.post("/dev/simulate", json=payload)
                resp.raise_for_status()
                last_response = resp.json()
                _render_response(last_response)
            except httpx.HTTPError as exc:
                print(f"\n[Error] Request failed: {exc}")
                print("Tip: start the server with `uvicorn app.main:app --reload` or pass `--in-process`.\n")
    finally:
        client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())

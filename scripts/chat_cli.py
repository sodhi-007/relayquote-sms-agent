#!/usr/bin/env python3
"""Interactive terminal SMS simulator for Angad AI Services intake & quoting pipeline."""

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
    print("  Angad AI Services — Interactive SMS Intake & Quoting Simulator")
    print(f"  Mode: {mode} | Phone: {phone} | Tenant: {tenant_id}")
    print("  Commands:")
    print("    :submit       Submit a sample web requirements form for active form_token")
    print("    :quote        Fetch JSON quote for active quote_token")
    print("    :retry        Resend last MessageSid (test deduplication)")
    print("    :followups    Run POST /jobs/followups sweep")
    print("    :phone <num>  Switch simulated phone number")
    print("    :quit         Exit")
    print("=" * 72)


def _render_response(data: dict[str, Any]) -> None:
    reply = data.get("reply") or ""
    step = data.get("workflow_step")
    consent = data.get("consent_status")
    client_type = data.get("client_type")
    dedup = data.get("deduplicated")
    llm_called = data.get("llm_called")
    form_url = data.get("form_url")
    quote_url = data.get("quote_url")
    quote_ref = data.get("quote_ref")
    handoff_reason = data.get("handoff_reason")

    cap = 320 if ("http://" in reply or "https://" in reply) else 160
    if dedup:
        print("\n[Angad AI] <Response/> (duplicate MessageSid dropped)")
    elif not reply:
        print("\n[Angad AI] <Response/> (suppressed — no outbound SMS)")
    else:
        print(f"\n[Angad AI] ({len(reply)}/{cap} chars): {reply}")

    meta = [f"step={step}", f"consent={consent}", f"llm_called={llm_called}"]
    if client_type:
        meta.append(f"client_type={client_type}")
    if quote_ref:
        meta.append(f"quote_ref={quote_ref}")
    if handoff_reason:
        meta.append(f"handoff_reason={handoff_reason}")
    print("  Status:", " | ".join(meta))
    if form_url:
        print(f"  Form URL:  {form_url}  (tip: type :submit to post a sample form)")
    if quote_url:
        print(f"  Quote URL: {quote_url}  (tip: type :quote to inspect JSON)")
    print()


def _sample_payload(client_type: str) -> dict[str, Any]:
    if client_type == "organization":
        return {
            "company_name": "Northstar Operations Inc.",
            "industry": "Logistics & Distribution",
            "total_headcount": 60,
            "expected_ai_users": 35,
            "target_departments": ["Customer Support", "Operations & Finance", "Sales & Lead Intake"],
            "workflow_notes": "High support ticket volume, manual PDF invoice entry, and slow internal SOP search.",
            "existing_tech_stack": "HubSpot, Zendesk, Postgres, Slack, AWS",
            "compliance_needs": ["canada_residency", "pii_soc2"],
            "hosting_preference": "cloud",
            "monthly_volume": "25000",
            "kb_size": "medium",
            "kpis_timeline": "Cut ticket handling time by 40% within 60 days",
        }
    return {
        "name": "Alex Rivera",
        "role": "Founder",
        "team_size": 3,
        "bottlenecks": "Triaging Gmail inbox, summarizing PDF proposals, and following up with SMS leads.",
        "daily_tools": ["Gmail", "Google Drive", "Notion", "HubSpot"],
        "other_tools": "Twilio",
        "goal_30_day": "Automate inbound lead qualification and document Q&A within 30 days.",
        "monthly_volume": "2500",
        "timeline": "30 days",
        "budget_band": "$2k-$5k",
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
                ctype = last_response.get("client_type") or "individual"
                if not token:
                    print("No active form_token yet. Send 'Hello' and your team size first.\n")
                    continue
                seg = "individual" if ctype == "individual" else "org"
                resp = client.post(f"/req/{seg}/{token}", json=_sample_payload(ctype))
                resp.raise_for_status()
                print(f"\n[Form Submitted -> /req/{seg}/{token}]")
                print(json.dumps(resp.json(), indent=2))
                print("Tip: Now text DONE to receive your analysis/questions via TwiML!\n")
                continue
            if cmd == ":quote":
                qtoken = last_response.get("quote_token")
                if not qtoken:
                    print("No quote generated yet.\n")
                    continue
                resp = client.get(f"/quote/{qtoken}.json")
                resp.raise_for_status()
                print(f"\n[Quote JSON -> /quote/{qtoken}.json]")
                print(json.dumps(resp.json(), indent=2), "\n")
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

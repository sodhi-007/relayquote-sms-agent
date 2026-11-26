#!/usr/bin/env python3
"""Interactive terminal SMS simulator for RelayQuote MVP."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from typing import Any, Optional

import httpx


def _print_banner(mode: str, phone: str, tenant_id: str) -> None:
    print("=" * 68)
    print("  RelayQuote SMS Simulator (Ontario Auto Pre-Quote)")
    print(f"  Mode: {mode} | Phone: {phone} | Tenant: {tenant_id}")
    print("  Commands: :retry (resend last MessageSid) | :followups | :phone <num> | :quit")
    print("=" * 68)


def _render_response(data: dict[str, Any]) -> None:
    reply = data.get("reply") or ""
    step = data.get("workflow_step")
    consent = data.get("consent_status")
    dedup = data.get("deduplicated")
    llm_called = data.get("llm_called")
    quote_id = data.get("bms_quote_id")
    handoff_reason = data.get("handoff_reason")

    if dedup:
        print("\n[RelayQuote] <Response/> (duplicate MessageSid dropped)")
    elif not reply:
        print("\n[RelayQuote] <Response/> (suppressed — no outbound SMS)")
    else:
        print(f"\n[RelayQuote] ({len(reply)}/160 chars): {reply}")

    meta_parts = [f"step={step}", f"consent={consent}", f"llm_called={llm_called}"]
    if quote_id:
        meta_parts.append(f"bms_quote_id={quote_id}")
    if handoff_reason:
        meta_parts.append(f"handoff_reason={handoff_reason}")
    print("  Status:", " | ".join(meta_parts))
    print("  Fields:", json.dumps(data.get("collected_fields", {}), ensure_ascii=False))
    missing = data.get("missing_fields", [])
    if missing and step == "COLLECTING":
        print("  Missing:", ", ".join(missing))
    print()


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive RelayQuote SMS CLI simulator")
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000",
        help="Running RelayQuote API base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--in-process",
        action="store_true",
        help="Run directly against the FastAPI app in-process (uses local SQLite if Postgres is unavailable)",
    )
    parser.add_argument("--phone", default="+14165550199", help="Simulated customer phone number")
    parser.add_argument("--tenant", default="demo-ontario-brokerage", help="Tenant ID")
    args = parser.parse_args()

    phone = args.phone
    tenant_id = args.tenant
    last_payload: Optional[dict[str, Any]] = None

    client: Any
    mode_label: str

    if args.in_process:
        from fastapi.testclient import TestClient

        from app.db import configure_database, init_db
        from app.main import app

        configure_database("sqlite:///./relayquote_cli.db")
        init_db()
        client = TestClient(app)
        mode_label = "in-process (sqlite:///./relayquote_cli.db)"
    else:
        client = httpx.Client(base_url=args.url.rstrip("/"), timeout=15.0)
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
                _render_response(resp.json())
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
                _render_response(resp.json())
            except httpx.HTTPError as exc:
                print(f"\n[Error] Could not reach {args.url}: {exc}")
                print("Tip: start the server with `uvicorn app.main:app --reload` or pass `--in-process`.\n")
    finally:
        client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())

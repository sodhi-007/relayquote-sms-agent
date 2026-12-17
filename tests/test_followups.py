"""Phase 4: follow-ups for quiet clients, silent archiving, the admin page and proposal timing."""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import clear_settings_cache
from app.db import Conversation, Job, Message, Proposal, ensure_utc, get_session_factory, utcnow
from app.followups import _claim, run_followup_sweep
from app.rules import can_send
from app.worker import register_periodic, run_due_periodic, run_pending_jobs
from test_pipeline import _INTAKE_PAYLOAD, test_client  # noqa: F401  (fixture)
from test_whatsapp_cloud import USER_DIGITS, _deliver, _payload, _sent, graph  # noqa: F401  (fixture)


def _say(client: TestClient, phone: str, body: str) -> dict[str, Any]:
    resp = client.post("/dev/simulate", json={"phone": phone, "body": body})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _with_proposal(client: TestClient, phone: str) -> None:
    token = _say(client, phone, "Hello")["form_token"]
    assert client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD).status_code == 200
    assert run_pending_jobs() == 1


def _conv() -> Conversation:
    with get_session_factory()() as db:
        conv = db.scalars(select(Conversation)).one()
        db.expunge(conv)
        return conv


def _sweep(hours_after_waiting: float, *, dry_run: bool = False) -> list[tuple[str, str, bool, str]]:
    """Run the sweep as if ``hours_after_waiting`` had passed since the client's turn began."""
    with get_session_factory()() as db:
        since = ensure_utc(db.scalars(select(Conversation)).one().waiting_since)
        actions = run_followup_sweep(db, now=since + timedelta(hours=hours_after_waiting), dry_run=dry_run)
        return [(a.action, a.text, a.delivered, a.channel) for a in actions]


def _history(client: TestClient, phone: str) -> list[str]:
    return [i["text"] for i in client.post("/dev/chat-history", json={"phone": phone}).json()["items"]]


# ---------------------------------------------------------------------------------------------
# Schedule: 48 h, 5 days, then archived after 14 days; a reply picks the conversation back up
# ---------------------------------------------------------------------------------------------


def test_quiet_intake_gets_two_reminders_then_is_archived_and_reopens(test_client: TestClient) -> None:
    phone = "web-11110000000000000000000000000001"
    _say(test_client, phone, "Hello")
    assert _conv().waiting_since is not None and _conv().followup_count == 0

    assert _sweep(47) == []  # not yet
    [(action, text, delivered, channel)] = _sweep(49)
    assert (action, delivered, channel) == ("reminder_1", True, "web")
    assert "/intake/" in text and len(text) <= 320
    assert text in _history(test_client, phone)  # the web chat shows it
    assert _sweep(49) == []  # already sent: never twice
    assert _sweep(100) == []  # second reminder waits for 5 days

    [(action, text, _, _)] = _sweep(121)
    assert action == "reminder_2" and text.startswith("Last check-in")
    assert _sweep(200) == []

    messages_before = len(_history(test_client, phone))
    [(action, text, delivered, _)] = _sweep(337)
    assert action == "archived" and text == "" and not delivered
    conv = _conv()
    assert conv.workflow_step == "ARCHIVED" and not can_send(conv)
    assert len(_history(test_client, phone)) == messages_before  # archived silently
    assert _sweep(1000) == []

    # The client comes back: same place, clock and count reset.
    data = _say(test_client, phone, "hi, sorry for the delay")
    assert data["workflow_step"] == "AWAITING_INTAKE"
    assert "/intake/" in data["reply"]
    conv = _conv()
    assert conv.followup_count == 0 and (conv.collected_fields or {}).get("archived_from") is None


def test_a_client_reply_resets_the_reminder_count(test_client: TestClient) -> None:
    phone = "web-11110000000000000000000000000002"
    _say(test_client, phone, "Hello")
    assert [a[0] for a in _sweep(49)] == ["reminder_1"]
    _say(test_client, phone, "still deciding")
    assert _conv().followup_count == 0
    assert _sweep(47) == []
    assert [a[0] for a in _sweep(49)] == ["reminder_1"]  # first reminder again, not the last one


def test_reminders_are_never_sent_back_to_back(test_client: TestClient) -> None:
    """After downtime both reminders may be overdue: only one goes out, the next at least a day later."""
    _say(test_client, "web-11110000000000000000000000000003", "Hello")
    assert [a[0] for a in _sweep(130)] == ["reminder_1"]
    assert _sweep(131) == []
    assert [a[0] for a in _sweep(155)] == ["reminder_2"]


def test_proposal_and_scope_reminders_carry_the_link_and_next_step(test_client: TestClient) -> None:
    phone = "web-11110000000000000000000000000004"
    _with_proposal(test_client, phone)
    proposal_sent_at = ensure_utc(_conv().waiting_since)
    [(action, text, _, _)] = _sweep(49)
    with get_session_factory()() as db:
        proposal = db.scalars(select(Proposal)).one()
    assert action == "reminder_1" and proposal.ref in text and f"/proposal/{proposal.token}" in text
    assert "Accept" in text and len(text) <= 320
    assert proposal_sent_at >= ensure_utc(proposal.sent_at) - timedelta(seconds=5)  # clock starts at the proposal

    assert _say(test_client, phone, "Accept")["workflow_step"] == "AWAITING_SCOPE_CONFIRM"
    [(action, text, _, _)] = _sweep(49)
    assert action == "reminder_1" and "CONFIRM" in text and proposal.ref in text

    # Archived while waiting for CONFIRM, then the client confirms: it still locks.
    assert [a[0] for a in _sweep(400)] == ["archived"]
    assert _say(test_client, phone, "CONFIRM")["workflow_step"] == "ACCEPTED"


def test_only_waiting_and_reachable_conversations_are_followed_up(test_client: TestClient) -> None:
    steps = {}
    for n, body in enumerate(["STOP", "Talk to Angad", "Hello"]):
        phone = f"web-2222000000000000000000000000000{n}"
        _say(test_client, phone, "Hello")
        steps[body] = _say(test_client, phone, body)["conversation_id"] if body != "Hello" else None
    phone = "web-22220000000000000000000000000009"  # closed: Not interested -> Yes
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Not interested")
    assert _say(test_client, phone, "Yes, close it")["workflow_step"] == "REJECTED"
    _with_proposal(test_client, "web-22220000000000000000000000000008")
    _say(test_client, "web-22220000000000000000000000000008", "Accept")
    _say(test_client, "web-22220000000000000000000000000008", "CONFIRM")  # ACCEPTED

    with get_session_factory()() as db:
        actions = run_followup_sweep(db, now=utcnow() + timedelta(days=30))
        by_step = sorted(a.step for a in actions)
        reached = {str(a.conversation.id) for a in actions}
    assert by_step == ["AWAITING_INTAKE"]  # only the plain "Hello" conversation
    assert steps["STOP"] not in reached and steps["Talk to Angad"] not in reached


def test_dry_run_changes_nothing(test_client: TestClient) -> None:
    phone = "web-11110000000000000000000000000005"
    _say(test_client, phone, "Hello")
    before = len(_history(test_client, phone))
    [(action, text, delivered, _)] = _sweep(49, dry_run=True)
    assert action == "reminder_1" and text and not delivered
    assert _conv().followup_count == 0 and len(_history(test_client, phone)) == before


def test_two_sweeps_at_once_send_once(test_client: TestClient) -> None:
    _say(test_client, "web-11110000000000000000000000000006", "Hello")
    factory = get_session_factory()
    with factory() as a, factory() as b:
        conv_a = a.scalars(select(Conversation)).one()
        conv_b = b.scalars(select(Conversation)).one()
        now = utcnow()
        assert _claim(a, conv_a, "AWAITING_INTAKE", "reminder_1", now) is True
        assert _claim(b, conv_b, "AWAITING_INTAKE", "reminder_1", now) is False


def test_followups_endpoint_reports_and_is_protected(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _say(test_client, "web-11110000000000000000000000000007", "Hello")
    with get_session_factory()() as db:
        db.scalars(select(Conversation)).one().waiting_since = utcnow() - timedelta(days=20)
        db.commit()
    preview = test_client.post("/jobs/followups", json={"dry_run": True}).json()
    assert preview["dry_run"] and preview["archived"] == 1 and _conv().workflow_step == "AWAITING_INTAKE"
    done = test_client.post("/jobs/followups").json()
    assert done["archived"] == 1 and _conv().workflow_step == "ARCHIVED"

    monkeypatch.setenv("JOBS_API_KEY", "jobs-secret")
    clear_settings_cache()
    assert test_client.post("/jobs/followups").status_code == 401


# ---------------------------------------------------------------------------------------------
# WhatsApp: free text inside 24 h, an approved template after, nothing without one
# ---------------------------------------------------------------------------------------------


def _whatsapp_client(client: TestClient) -> None:
    assert _deliver(client, _payload("Hello")).status_code == 200


def test_whatsapp_reminder_outside_24h_needs_a_template(test_client: TestClient, graph: MagicMock) -> None:
    _whatsapp_client(test_client)
    sent_before = len(_sent(graph))
    [(action, _, delivered, channel)] = _sweep(49)
    assert action == "reminder_1" and not delivered and channel == "needs_whatsapp_template"
    assert len(_sent(graph)) == sent_before  # free text would be rejected by Meta: nothing sent
    assert _conv().followup_count == 1  # the schedule still moves on


def test_whatsapp_reminder_uses_the_approved_template(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHATSAPP_REMINDER_TEMPLATE", "intake_reminder")
    monkeypatch.setenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US")
    clear_settings_cache()
    _whatsapp_client(test_client)
    [(action, text, delivered, channel)] = _sweep(49)
    assert (action, delivered, channel) == ("reminder_1", True, "whatsapp_template")
    body = _sent(graph)[-1]
    assert body["type"] == "template" and body["to"] == f"+{USER_DIGITS}"
    assert body["template"]["name"] == "intake_reminder" and body["template"]["language"] == {"code": "en_US"}
    [param] = body["template"]["components"][0]["parameters"]
    assert param["text"] == text and "\n" not in param["text"]
    with get_session_factory()() as db:
        assert db.scalar(select(Message).where(Message.direction == "OUTBOUND", Message.body == text)) is not None


def test_whatsapp_reminder_inside_24h_is_plain_text(
    test_client: TestClient, graph: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FOLLOWUP_FIRST_HOURS", "12")
    clear_settings_cache()
    _whatsapp_client(test_client)
    [(action, text, delivered, channel)] = _sweep(13)
    assert (action, delivered, channel) == ("reminder_1", True, "whatsapp_text")
    assert _sent(graph)[-1]["type"] == "text" and _sent(graph)[-1]["text"]["body"] == text


def test_opted_out_whatsapp_client_gets_nothing(test_client: TestClient, graph: MagicMock) -> None:
    _whatsapp_client(test_client)
    assert _deliver(test_client, _payload("STOP")).status_code == 200
    sent_before = len(_sent(graph))
    assert _sweep(49) == [] and _sweep(400) == []
    assert len(_sent(graph)) == sent_before


# ---------------------------------------------------------------------------------------------
# The worker runs the sweep on its own schedule
# ---------------------------------------------------------------------------------------------


def test_periodic_task_runs_once_per_interval() -> None:
    calls: list[int] = []
    register_periodic("test_tick", 3600, lambda: calls.append(1))
    try:
        assert "test_tick" in run_due_periodic(now=1000.0)
        assert "test_tick" not in run_due_periodic(now=1000.0 + 3599)
        assert "test_tick" in run_due_periodic(now=1000.0 + 3600)
        assert len(calls) == 2
    finally:
        from app import worker

        worker._PERIODIC.pop("test_tick", None)


def test_a_failing_periodic_task_does_not_stop_the_worker() -> None:
    def boom() -> None:
        raise RuntimeError("database blip")

    register_periodic("test_boom", 60, boom)
    try:
        assert "test_boom" not in run_due_periodic(now=5.0)
    finally:
        from app import worker

        worker._PERIODIC.pop("test_boom", None)


# ---------------------------------------------------------------------------------------------
# Proposal timing and the admin page
# ---------------------------------------------------------------------------------------------


def test_minutes_to_send_is_recorded_and_late_proposals_are_flagged(
    test_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    phone = "web-11110000000000000000000000000010"
    token = _say(test_client, phone, "Hello")["form_token"]
    assert test_client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD).status_code == 200
    with get_session_factory()() as db:
        job = db.scalars(select(Job)).one()
        job.created_at = utcnow() - timedelta(minutes=40)  # the intake arrived 40 minutes ago
        job.run_after = utcnow()
        db.commit()
    with caplog.at_level(logging.WARNING, logger="angad_ai.proposal_agent"):
        assert run_pending_jobs() == 1
    with get_session_factory()() as db:
        minutes = db.scalars(select(Proposal)).one().audit["minutes_to_send"]
    assert 39.5 <= minutes <= 41
    assert any(getattr(r, "event", "") == "proposal_late" for r in caplog.records)


def _basic(password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"angad:{password}".encode()).decode()}


def test_admin_page_is_hidden_until_configured_and_needs_the_password(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert test_client.get("/admin/proposals").status_code == 404
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")
    clear_settings_cache()
    assert test_client.get("/admin/proposals").status_code == 401
    assert test_client.get("/admin/proposals", headers=_basic("wrong")).status_code == 401
    assert test_client.get("/admin/proposals", headers=_basic("admin-secret")).status_code == 200


def test_admin_page_lists_proposals_with_timing_and_no_raw_phone(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")
    clear_settings_cache()
    phone = "+14165550777"
    _with_proposal(test_client, phone)
    page = test_client.get("/admin/proposals", headers=_basic("admin-secret"))
    with get_session_factory()() as db:
        proposal = db.scalars(select(Proposal)).one()
    assert page.status_code == 200 and proposal.ref in page.text and "Maple Dental" in page.text
    assert "4165550777" not in page.text and "noindex" in page.headers.get("X-Robots-Tag", "")
    data = test_client.get("/admin/proposals?format=json", headers=_basic("admin-secret")).json()
    [row] = data["proposals"]
    assert row["ref"] == proposal.ref and row["status"] == "SENT" and row["requests"] >= 1
    assert isinstance(row["minutes_to_send"], float)
    assert data["summary"]["conversations_by_step"] == {"PROPOSAL_SENT": 1}
    assert data["summary"]["first_proposals_timed"] == 1 and data["summary"]["late_first_proposals"] == 0

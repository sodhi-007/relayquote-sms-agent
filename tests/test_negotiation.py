"""Phase 3: negotiation, the scope lock and closing (app/negotiation.py, revise_proposal job)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import negotiation
from app.db import Acceptance, Conversation, Handoff, Job, Message, Proposal, get_session_factory, utcnow
from app.llm_client import LLMClient
from app.proposal_checks import check_answer, validate_draft
from app.proposal_mock import mock_devise_proposal
from app.schemas import ProposalDraft, ProposalReplyIntent, RevisionNote, SpecificRequest
from app.worker import run_pending_jobs
from test_pipeline import _INTAKE_PAYLOAD, test_client  # noqa: F401  (fixture)


def _say(client: TestClient, phone: str, body: str) -> dict[str, Any]:
    resp = client.post("/dev/simulate", json={"phone": phone, "body": body})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _with_proposal(client: TestClient, phone: str) -> None:
    token = _say(client, phone, "Hello")["form_token"]
    assert client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD).status_code == 200
    assert run_pending_jobs() == 1
    assert _say(client, phone, "DONE")["workflow_step"] == "PROPOSAL_SENT"


def _proposals() -> list[Proposal]:
    with get_session_factory()() as db:
        rows = list(db.scalars(select(Proposal).order_by(Proposal.version)).all())
        db.expunge_all()
        return rows


def _conversation() -> Conversation:
    with get_session_factory()() as db:
        conv = db.scalars(select(Conversation)).one()
        db.expunge(conv)
        return conv


def _jobs(kind: str) -> list[Job]:
    with get_session_factory()() as db:
        rows = list(db.scalars(select(Job).where(Job.kind == kind)).all())
        db.expunge_all()
        return rows


# ---------------------------------------------------------------------------------------------
# Closing: one-tap confirmation, then nothing more is sent
# ---------------------------------------------------------------------------------------------


def test_not_interested_asks_once_then_closes_and_can_reopen(test_client: TestClient) -> None:
    phone = "+14165558001"
    _with_proposal(test_client, phone)

    ask = _say(test_client, phone, "Not interested")
    assert "Close your request?" in ask["reply"] and ask["workflow_step"] == "PROPOSAL_SENT"
    assert [b["title"] for b in ask["reply_buttons"]] == ["Yes, close it", "No, keep it open"]
    kept = _say(test_client, phone, "No, keep it open")
    assert kept["workflow_step"] == "PROPOSAL_SENT" and "stays open" in kept["reply"]
    assert [b["title"] for b in kept["reply_buttons"]] == ["Accept", "Request changes", "Not interested"]

    _say(test_client, phone, "no thanks")
    closed = _say(test_client, phone, "Yes, close it")
    assert closed["workflow_step"] == "REJECTED" and "won't hear from us again" in closed["reply"]
    assert [p.status for p in _proposals()] == ["REJECTED"]
    assert "closed" in _say(test_client, phone, "DONE")["reply"]
    assert _say(test_client, phone, "can you add Slack?")["workflow_step"] == "REJECTED"

    again = _say(test_client, phone, "hi")
    assert again["workflow_step"] == "AWAITING_INTAKE" and "/intake/" in again["reply"]


def test_closing_while_drafting_cancels_the_proposal(test_client: TestClient) -> None:
    phone = "+14165558002"
    token = _say(test_client, phone, "Hello")["form_token"]
    test_client.post(f"/intake/{token}", json=_INTAKE_PAYLOAD)
    _say(test_client, phone, "Not interested")
    assert _say(test_client, phone, "Yes")["workflow_step"] == "REJECTED"
    [job] = _jobs("draft_proposal")
    assert job.status == "cancelled"
    assert run_pending_jobs() == 0 and _proposals() == []


def test_closing_while_revising_cancels_the_revision(test_client: TestClient) -> None:
    phone = "+14165558003"
    _with_proposal(test_client, phone)
    assert _say(test_client, phone, "Please add a Slack alert for urgent bookings")["workflow_step"] == "REVISING"
    _say(test_client, phone, "Not interested")
    assert _say(test_client, phone, "Yes, close it")["workflow_step"] == "REJECTED"
    assert [j.status for j in _jobs("revise_proposal")] == ["cancelled"]
    assert run_pending_jobs() == 0
    assert [p.status for p in _proposals()] == ["REJECTED"]


def test_stop_while_revising_discards_the_new_version(test_client: TestClient) -> None:
    phone = "+14165558004"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Please add a Slack alert for urgent bookings")
    _say(test_client, phone, "STOP")
    assert run_pending_jobs() == 1
    assert [p.status for p in _proposals()] == ["SENT", "DISCARDED"]
    with get_session_factory()() as db:
        bodies = [m.body for m in db.scalars(select(Message).where(Message.direction == "OUTBOUND"))]
    assert not any("updated proposal" in b for b in bodies)


# ---------------------------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------------------------


def test_questions_are_answered_from_the_proposal_or_passed_to_angad(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    emails: list[str] = []
    monkeypatch.setattr("app.negotiation.notify_owner", lambda db, subject, body, conversation=None: emails.append(subject))
    phone = "+14165558005"
    _with_proposal(test_client, phone)

    answered = _say(test_client, phone, "What does UC1 include?")
    assert answered["workflow_step"] == "PROPOSAL_SENT" and answered["llm_called"] is True
    assert "Phase 1 deliverables" in answered["reply"] and "Reply Accept" in answered["reply"]
    assert emails == []

    forwarded = _say(test_client, phone, "How long will phase 1 take?")
    assert forwarded["workflow_step"] == "PROPOSAL_SENT" and "passed it to Angad" in forwarded["reply"]
    assert len(emails) == 1 and emails[0].startswith("Client question: Maple Dental")
    with get_session_factory()() as db:
        assert db.scalars(select(Handoff)).all() == []  # the automated flow carries on


def test_an_answer_with_an_invented_price_is_never_sent(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pricey(self: LLMClient, context: dict) -> ProposalReplyIntent:
        return ProposalReplyIntent(kind="question", answer="Training costs $999 extra.")

    monkeypatch.setattr(LLMClient, "classify_proposal_reply", pricey)
    phone = "+14165558006"
    _with_proposal(test_client, phone)
    reply = _say(test_client, phone, "Does training cost $999 extra?")["reply"]
    assert "$999" not in reply and "passed it to Angad" in reply


def test_followup_receives_conditions_and_keeps_a_long_answer_complete(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = "+15555558008"
    _with_proposal(test_client, phone)
    proposal = _proposals()[0]
    expected = {c["request_id"]: c for c in proposal.draft["request_coverage"]}
    answer = ("Direct booking depends on vendor access. Staff can review the suggested appointment "
              "and enter it in the calendar until the vendor enables and verifies scheduling access.")

    def classify(self: LLMClient, context: dict) -> ProposalReplyIntent:
        for request in context["proposal"]["requests"]:
            coverage = expected[request["id"]]
            for field in ("explanation", "status", "alternative", "use_case_ref"):
                assert request[field] == coverage[field]
        return ProposalReplyIntent(kind="question", answer=answer)

    monkeypatch.setattr(LLMClient, "classify_proposal_reply", classify)
    reply = _say(test_client, phone, "Can it book directly?")["reply"]
    assert answer in reply and f"/proposal/{proposal.token}" in reply and len(reply) <= 320


def test_an_answer_too_long_for_a_reply_links_to_the_proposal_instead_of_being_forwarded(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = "+15555558009"
    _with_proposal(test_client, phone)
    proposal = _proposals()[0]
    answer = ("Booking needs vendor access first, and staff confirm each slot until then. " * 5).strip()
    assert 300 < len(answer) <= 400
    monkeypatch.setattr(
        LLMClient, "classify_proposal_reply",
        lambda self, context: ProposalReplyIntent(kind="question", answer=answer),
    )
    reply = _say(test_client, phone, "Can it book directly?")["reply"]
    assert f"/proposal/{proposal.token}" in reply and "..." not in reply
    assert reply != negotiation.QUESTION_FORWARDED_REPLY  # no valid answer goes to an empty inbox


def test_check_answer_allows_only_amounts_from_the_proposal() -> None:
    allowed = "Phase 1 build $5,200 ... client said about $12k overdue"
    assert check_answer("Phase 1 is $5,200 one-time.", allowed) == []
    assert check_answer("It is about $12k overdue today.", allowed) == []
    assert "not in the proposal" in check_answer("Phase 2 is $3,000.", allowed)[0]
    assert check_answer("It costs $5.", allowed)
    assert check_answer("", allowed) == ["The answer is empty."]


# ---------------------------------------------------------------------------------------------
# Revisions
# ---------------------------------------------------------------------------------------------


def test_withdrawn_and_new_requests_and_a_cheaper_ask(test_client: TestClient) -> None:
    phone = "+14165558007"
    _with_proposal(test_client, phone)

    assert _say(test_client, phone, "We no longer need R2")["workflow_step"] == "REVISING"
    run_pending_jobs()
    v1, v2 = _proposals()
    assert [r["id"] for r in v2.requests] == ["R1"] and v2.audit["dropped_requests"][0]["id"] == "R2"
    page = test_client.get(f"/proposal/{v2.token}").text
    assert "What changed in version 2" in page and "Removed at your request" in page

    _say(test_client, phone, "Please add a Slack alert for urgent bookings")
    run_pending_jobs()
    v3 = _proposals()[-1]
    assert [r["id"] for r in v3.requests] == ["R1", "R3"]  # R2 is never reused

    _say(test_client, phone, "Can you make phase 1 cheaper?")
    run_pending_jobs()
    v4 = _proposals()[-1]
    assert v4.version == 4 and [p.status for p in _proposals()] == ["SUPERSEDED"] * 3 + ["SENT"]
    [note] = v4.draft["revision_notes"]
    assert note["change_id"] == "C1" and note["outcome"] in ("partly", "not_possible")
    assert v4.pricing["phase1_build_usd"] <= v3.pricing["phase1_build_usd"]
    pdf = test_client.get(f"/proposal/{v4.token}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_classifier_outage_still_treats_the_message_as_a_change(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(self: LLMClient, context: dict) -> ProposalReplyIntent:
        raise httpx.ConnectError("provider down")

    monkeypatch.setattr(LLMClient, "classify_proposal_reply", down)
    phone = "+14165558008"
    _with_proposal(test_client, phone)
    assert _say(test_client, phone, "Move the second use case into phase 1 please")["workflow_step"] == "REVISING"
    [job] = _jobs("revise_proposal")
    assert job.payload["changes"] == [{"id": "C1", "text": "Move the second use case into phase 1 please"}]


def test_after_the_version_limit_angad_finalizes(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.negotiation.MAX_PROPOSAL_VERSIONS", 2)
    phone = "+14165558009"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Please add a Slack alert for urgent bookings")
    run_pending_jobs()
    limit = _say(test_client, phone, "Please also add a weekly report for the owner")
    assert limit["handed_off"] is True and limit["handoff_reason"] == "REVISION_LIMIT"
    assert "Angad will finalize" in limit["reply"]


def test_a_revision_that_never_passes_falls_back_to_angad(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def always_bad(self: LLMClient, payload: dict, *args: Any) -> ProposalDraft:
        draft = mock_devise_proposal(payload)  # no revision notes: change C1 is never answered
        draft.revision_notes = []
        return draft

    monkeypatch.setattr(LLMClient, "revise_proposal", always_bad)
    monkeypatch.setattr(LLMClient, "repair_proposal", always_bad)
    phone = "+14165558010"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Move the second use case into phase 1 please")
    run_pending_jobs()
    [job] = _jobs("revise_proposal")
    assert job.status == "queued" and "Change C1 is not answered" in job.last_error

    run_pending_jobs(now=utcnow() + timedelta(minutes=26))
    conversation = _conversation()
    assert conversation.workflow_step == "HANDED_OFF"
    with get_session_factory()() as db:
        handoff = db.scalars(select(Handoff)).one()
        assert handoff.reason == "REVISION_FAILOVER" and "C1. Move the second use case" in handoff.summary
    assert [p.status for p in _proposals()] == ["SENT"]  # the client keeps the version they have
    assert conversation.collected_fields["pending_sms_prompt"].startswith("Sorry, your updated proposal")


# ---------------------------------------------------------------------------------------------
# The scope lock
# ---------------------------------------------------------------------------------------------


def test_scope_confirmation_reminds_and_can_go_back_to_changes(test_client: TestClient) -> None:
    phone = "+14165558011"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Accept")
    reminder = _say(test_client, phone, "yes")
    assert reminder["workflow_step"] == "AWAITING_SCOPE_CONFIRM" and "reply CONFIRM" in reminder["reply"]
    back = _say(test_client, phone, "Request changes")
    assert back["workflow_step"] == "PROPOSAL_SENT" and "What would you like to change" in back["reply"]
    # After "Request changes", even a short description counts as the change
    assert _say(test_client, phone, "add Slack")["workflow_step"] == "REVISING"


def test_a_changed_proposal_is_never_locked(test_client: TestClient) -> None:
    phone = "+14165558012"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Accept")
    with get_session_factory()() as db:
        proposal = db.scalars(select(Proposal)).one()
        proposal.pricing = {**proposal.pricing, "phase1_build_usd": 1}
        db.commit()
    result = _say(test_client, phone, "CONFIRM")
    assert result["handed_off"] is True and result["handoff_reason"] == "SCOPE_LOCK_FAILED"
    with get_session_factory()() as db:
        assert db.scalars(select(Acceptance)).all() == []


def test_a_stale_offer_is_offered_again_instead_of_locked(test_client: TestClient) -> None:
    phone = "+14165558013"
    _with_proposal(test_client, phone)
    _say(test_client, phone, "Accept")
    with get_session_factory()() as db:
        conv = db.scalars(select(Conversation)).one()
        conv.collected_fields = {**conv.collected_fields, "scope_proposal_id": str(uuid.uuid4())}
        db.commit()
    again = _say(test_client, phone, "CONFIRM")
    assert again["workflow_step"] == "AWAITING_SCOPE_CONFIRM" and "Reply CONFIRM" in again["reply"]
    assert _say(test_client, phone, "CONFIRM")["workflow_step"] == "ACCEPTED"


# ---------------------------------------------------------------------------------------------
# Checks for revisions
# ---------------------------------------------------------------------------------------------


def test_every_requested_change_needs_exactly_one_note() -> None:
    requests = [SpecificRequest(id="R1", text="WhatsApp booking assistant")]
    draft = mock_devise_proposal(
        {"client_intake": {"business_name": "X", "pain_points": "Missed calls.", "specific_requests": [r.model_dump() for r in requests]},
         "catalog_matches": []}
    )
    assert validate_draft(draft, requests, set(), "", ["C1"]) == [
        "Change C1 is not answered; add exactly one revision_notes entry for it."
    ]
    note = RevisionNote(change_id="C1", outcome="done", explanation="Moved the report into phase 1.")
    draft.revision_notes = [note, note, RevisionNote(change_id="C9", outcome="done", explanation="Something else changed.")]
    errors = validate_draft(draft, requests, set(), "", ["C1"])
    assert "Change C1 is answered 2 times; keep exactly one entry." in errors
    assert any("C9, which is not one of the requested changes" in e for e in errors)
    draft.revision_notes = [note]
    assert validate_draft(draft, requests, set(), "", ["C1"]) == []

"""Proposal agent job (``draft_proposal``).

Phase 1 placeholder: the automatic proposal pipeline arrives in Phase 2. Until then a completed
intake goes straight to the planned fallback, so the client always hears back and Angad gets the
intake by email. ``fail_over`` is also the deadline handler the real agent will keep using.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.db import Conversation, Job
from app.worker import register_handler

DRAFT_PROPOSAL_JOB = "draft_proposal"
FAILOVER_MESSAGE = (
    "Sorry, your proposal is taking longer than expected. Angad will send it to you personally today."
)


def fail_over(db: Session, job: Job, reason: str = "No proposal was ready by the deadline") -> None:
    """Hand the client to Angad with their intake, and tell the client. Idempotent."""
    from app.engine import _save_state_fields, current_intake_record, handoff_to_human
    from app.ingest import send_proactive_sms
    from app.intake import intake_summary

    conversation = db.get(Conversation, job.conversation_id) if job.conversation_id else None
    if conversation is None or conversation.workflow_step != "DRAFTING":
        return  # already handed off, rejected, or restarted

    record = current_intake_record(db, conversation)
    notes = (conversation.collected_fields or {}).get("intake_notes") or []
    details = intake_summary(record) if record else "(no intake record found)"
    if notes:
        details += "\n\nClient messages:\n" + "\n".join(f"- {n}" for n in notes)
    handoff_to_human(db, conversation, "PROPOSAL_FAILOVER", f"{reason}.\n\n{details}")

    _save_state_fields(conversation, {"pending_sms_prompt": FAILOVER_MESSAGE})
    db.commit()
    if conversation.consent_status == "OPTED_IN":
        send_proactive_sms(db, conversation, FAILOVER_MESSAGE)


def _run_draft_proposal(db: Session, job: Job) -> None:
    fail_over(db, job, reason="The automatic proposal agent is not enabled yet (Phase 2)")


def _gave_up(db: Session, job: Job) -> None:
    fail_over(db, job)


register_handler(DRAFT_PROPOSAL_JOB, _run_draft_proposal, on_give_up=_gave_up)

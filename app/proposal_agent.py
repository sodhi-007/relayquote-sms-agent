"""The proposal agent: the ``draft_proposal`` and ``revise_proposal`` background jobs.

A fixed pipeline, not a free-roaming agent, so its timing is predictable and every guarantee
is enforced by code:

  A. Ground   (code)  top catalog matches for this client
  B. Devise   (AI)    ProposalDraft: use cases, an answer for every request, deliverables
  C. Check    (code)  proposal_checks.validate_draft; up to 2 AI repair rounds with the exact errors
  E. Critic   (AI)    does each answer really address its request? one repair round if not
  D. Price    (code)  pricing_engine.calculate_proposal_pricing (the AI never sets a price)
  F. Render   (code)  a stored Proposal version, its web page and PDF
  G. Send     (code)  only if the client is still waiting and opted in

A revision (Phase 3) runs the same pipeline from the version the client received plus their
numbered changes (C1, C2, ...); the checks then also require one revision note per change.

AI or network errors raise, so the worker retries the job (after 1, 3 and 9 minutes). If no
proposal is out by the job's deadline, ``fail_over`` tells the client Angad will send it
personally and emails Angad the intake.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Conversation, Job, Proposal, ensure_utc, utcnow
from app.followups import note_client_turn
from app.proposal_checks import KNOWN_COMPONENTS, normalize_draft, validate_draft
from app.rules import can_send, get_logger
from app.schemas import IntakeRecord, ProposalDraft, SpecificRequest
from app.worker import register_handler

logger = get_logger("angad_ai.proposal_agent")

DRAFT_PROPOSAL_JOB = "draft_proposal"
REVISE_PROPOSAL_JOB = "revise_proposal"
PROPOSAL_TARGET_MIN = 30  # the promise to the client; PROPOSAL_DEADLINE_MIN triggers the fallback
FAILOVER_MESSAGE = (
    "Sorry, your proposal is taking longer than expected. Angad will send it to you personally today."
)
REVISION_FAILOVER_MESSAGE = (
    "Sorry, your updated proposal is taking longer than expected. Angad will send it to you personally today."
)
# The state the client is in while each job works for them; a job only sends in that state.
WAITING_STEP = {DRAFT_PROPOSAL_JOB: "DRAFTING", REVISE_PROPOSAL_JOB: "REVISING"}
MAX_CHECK_REPAIRS = 2
# Skip optional steps (critic, extra repairs) after this long, to stay well inside the
# worker's 5-minute "stuck job" limit.
TIME_BUDGET_SECONDS = 240
CATALOG_MATCHES = 6


class ProposalRejected(RuntimeError):
    """The AI's draft still failed the checks after every repair round (the job is retried)."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("Draft failed checks: " + " | ".join(errors[:5]))
        self.errors = errors


# ---------------------------------------------------------------------------------------------
# A. Ground
# ---------------------------------------------------------------------------------------------


def ground(record: IntakeRecord) -> list[dict[str, Any]]:
    from app.pricing_engine import proposal_client_type
    from app.rag_analyzer import retrieve_use_cases

    query = " ".join(
        [record.business_description, record.workflows, record.pain_points, " ".join(record.systems_used)]
        + [r.text for r in record.specific_requests]
    )
    matches = retrieve_use_cases(query, proposal_client_type(record.team_size), top_k=CATALOG_MATCHES)
    return [
        {
            "id": uc.id,
            "name": uc.name,
            "summary": uc.summary,
            "complexity": uc.complexity,
            "components": uc.components,
        }
        for uc, _score in matches
    ]


def build_agent_payload(
    record: IntakeRecord, notes: list[str], catalog_matches: list[dict[str, Any]]
) -> dict[str, Any]:
    """What the AI sees. Phone numbers are never included; client text is marked untrusted."""
    return {
        "client_intake": record.model_dump(),
        "client_messages": notes,
        "catalog_matches": catalog_matches,
        "components": KNOWN_COMPONENTS,
    }


# ---------------------------------------------------------------------------------------------
# B, C, E. Devise, check and repair, critic
# ---------------------------------------------------------------------------------------------


def _review_payload(draft: ProposalDraft, record: IntakeRecord) -> dict[str, Any]:
    use_cases = {uc.ref: uc for uc in draft.use_cases}
    items = []
    for req in record.specific_requests:
        cov = next((c for c in draft.request_coverage if c.request_id == req.id), None)
        if cov is None:
            continue
        uc = use_cases.get(cov.use_case_ref or "")
        items.append(
            {
                "request_id": req.id,
                "request": req.text,
                "status": cov.status,
                "explanation": cov.explanation,
                "alternative": cov.alternative,
                "use_case": {"ref": uc.ref, "name": uc.name, "phase": uc.phase, "how_it_works": uc.how_it_works} if uc else None,
            }
        )
    return {
        "client_business": record.business_description, "workflows": record.workflows,
        "pain_points": record.pain_points, "constraints": draft.constraints, "requests": items,
        "hosting_mode": draft.sizing.hosting_mode, "phase1_deliverables": draft.phase1_deliverables,
        "use_cases": [{"ref": uc.ref, "name": uc.name, "phase": uc.phase, "how_it_works": uc.how_it_works}
                      for uc in draft.use_cases],
    }


def devise_checked_draft(
    llm: Any,
    payload: dict[str, Any],
    record: IntakeRecord,
    catalog_ids: set[str],
    audit: dict[str, Any],
    started: float,
    change_ids: Optional[list[str]] = None,
) -> ProposalDraft:
    """Return a draft that passes every check, or raise ProposalRejected.

    With ``change_ids`` this is a revision: ``payload`` holds previous_proposal and
    requested_changes, and every change must get exactly one revision note.
    """

    client_text = json.dumps(payload.get("client_intake") or {}, ensure_ascii=False) + " " + " ".join(
        payload.get("client_messages") or []
    )

    def check(step: str, candidate: ProposalDraft) -> list[str]:
        if not change_ids:
            candidate.revision_notes = []  # only revisions carry notes
        fixed = normalize_draft(candidate, record.specific_requests, client_text)
        if fixed:
            audit.setdefault("normalized", []).append({"step": step, "changes": fixed})
        errors = validate_draft(candidate, record.specific_requests, catalog_ids, client_text, change_ids)
        audit["rounds"].append({"step": step, "errors": errors})
        return errors

    if change_ids:
        draft = llm.revise_proposal(payload)
        errors = check("revise", draft)
    else:
        draft = llm.devise_proposal(payload)
        errors = check("devise", draft)
    repairs = 0
    while errors and repairs < MAX_CHECK_REPAIRS:
        repairs += 1
        draft = llm.repair_proposal(payload, draft, errors)
        errors = check(f"repair_{repairs}", draft)
    if errors:
        raise ProposalRejected(errors)

    if time.monotonic() - started > TIME_BUDGET_SECONDS:
        return draft
    try:
        verdict = llm.critique_proposal(_review_payload(draft, record))
        weak = [w for w in verdict.weak_answers if any(r.id == w.request_id for r in record.specific_requests)]
        audit["critic"] = [w.model_dump() for w in weak]
        audit["scope_issues"] = verdict.scope_issues
        if weak or verdict.scope_issues:
            problems = [
                f"{w.request_id}: {w.problem} Align the answer, use case and deliverables with the request and its prerequisites."
                for w in weak
            ] + verdict.scope_issues
            candidate = llm.repair_proposal(payload, draft, problems)
            if not check("critic_repair", candidate):
                draft = candidate
    except (httpx.HTTPError, ValidationError, ValueError, RuntimeError) as exc:
        # The critic is a second opinion: a failure here never blocks a valid draft.
        audit["critic_error"] = type(exc).__name__
    return draft


# ---------------------------------------------------------------------------------------------
# G. Send guard and delivery
# ---------------------------------------------------------------------------------------------


def can_send_proposal(conversation: Conversation, job_kind: str = DRAFT_PROPOSAL_JOB) -> bool:
    """Only send if the client may be messaged and is still waiting for this job's proposal."""
    return can_send(conversation) and conversation.workflow_step == WAITING_STEP[job_kind]


def send_proposal(db: Session, conversation: Conversation, proposal: Proposal, job: Optional[Job]) -> None:
    from app.engine import _save_state_fields
    from app.proposal_service import deliver_proposal, proposal_summary

    summary = proposal_summary(proposal)
    # Earlier versions stay readable but are marked as replaced.
    for older in db.scalars(
        select(Proposal).where(
            Proposal.conversation_id == conversation.id,
            Proposal.status == "SENT",
            Proposal.id != proposal.id,
        )
    ):
        older.status = "SUPERSEDED"
    # Marked sent before delivery, so a crash mid-send can never cause a second send on retry.
    proposal.status = "SENT"
    proposal.sent_at = utcnow()
    conversation.workflow_step = "PROPOSAL_SENT"
    _save_state_fields(
        conversation,
        {"pending_sms_prompt": summary, "proposal_token": proposal.token, "awaiting_change_details": False},
    )
    note_client_turn(conversation)  # the client's turn to reply; follow-ups count from here
    minutes = None
    if job is not None and job.created_at is not None:
        # From the client's complete intake (or change request) to the proposal going out.
        minutes = round((proposal.sent_at - ensure_utc(job.created_at)).total_seconds() / 60.0, 1)
        proposal.audit = {**(proposal.audit or {}), "minutes_to_send": minutes}
    db.commit()

    delivered = deliver_proposal(db, conversation, proposal)
    late = minutes is not None and minutes > PROPOSAL_TARGET_MIN
    extra = {
        "conversation_id": str(conversation.id),
        "tenant_id": conversation.tenant_id,
        "workflow_step": conversation.workflow_step,
        "llm_called": True,
        "event": "proposal_sent" if delivered else "proposal_ready_not_pushed",
        "detail": f"ref={proposal.ref} v{proposal.version} minutes_to_send={minutes} target={PROPOSAL_TARGET_MIN}",
    }
    if late:
        logger.warning("Proposal sent later than the 30-minute promise", extra={**extra, "event": "proposal_late"})
    logger.info("Proposal sent", extra=extra)


# ---------------------------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------------------------


def _run_draft_proposal(db: Session, job: Job) -> None:
    from app.engine import current_intake_record, latest_intake
    from app.llm_client import LLMClient
    from app.pricing_engine import calculate_proposal_pricing
    from app.proposal_service import create_proposal, proposal_for_job
    from app.rag_analyzer import get_use_case_map

    conversation = db.get(Conversation, job.conversation_id) if job.conversation_id else None
    if conversation is None or conversation.workflow_step != "DRAFTING":
        return  # sent already, handed off, opted out or restarted

    proposal = proposal_for_job(db, job.id)
    if proposal is None:
        record = current_intake_record(db, conversation)
        if record is None:
            fail_over(db, job, reason="No intake record was found")
            return
        started = time.monotonic()
        llm = LLMClient()
        notes = list((conversation.collected_fields or {}).get("intake_notes") or [])
        catalog = ground(record)
        payload = build_agent_payload(record, notes, catalog)
        intake_doc = latest_intake(db, conversation)
        audit: dict[str, Any] = {
            "rounds": [],
            "critic": [],
            "catalog_matches": [c["id"] for c in catalog],
            "intake_document_id": str(intake_doc.id) if intake_doc else None,
            "model": llm.settings.proposal_model or ("mock" if llm.settings.mock_llm else "default"),
            "attempt": job.attempts,
        }
        draft = devise_checked_draft(llm, payload, record, set(get_use_case_map()), audit, started)
        pricing = calculate_proposal_pricing(draft, record)
        audit["seconds"] = round(time.monotonic() - started, 1)
        proposal = create_proposal(db, conversation, job, record, draft, pricing, audit)

    if proposal.status != "READY":
        return  # already sent or discarded by an earlier attempt

    _send_or_discard(db, conversation, proposal, job)


def _send_or_discard(db: Session, conversation: Conversation, proposal: Proposal, job: Job) -> None:
    db.refresh(conversation)  # the client may have opted out or walked away while we drafted
    if not can_send_proposal(conversation, job.kind):
        proposal.status = "DISCARDED"
        db.commit()
        logger.info(
            "Proposal discarded: client no longer waiting",
            extra={
                "conversation_id": str(conversation.id),
                "workflow_step": conversation.workflow_step,
                "event": "proposal_discarded",
                "llm_called": False,
            },
        )
        return
    send_proposal(db, conversation, proposal, job)


def revised_requests(base: Proposal, payload: dict[str, Any]) -> tuple[list[SpecificRequest], list[dict]]:
    """The base version's requests minus withdrawn ones, plus the new ones (already numbered)."""
    drop = set(payload.get("drop_requests") or [])
    kept = [SpecificRequest.model_validate(r) for r in base.requests or [] if r.get("id") not in drop]
    dropped = [r for r in base.requests or [] if r.get("id") in drop]
    added = [SpecificRequest.model_validate(r) for r in payload.get("new_requests") or []]
    return kept + added, dropped


def _run_revise_proposal(db: Session, job: Job) -> None:
    from app.engine import current_intake_record
    from app.llm_client import LLMClient
    from app.pricing_engine import calculate_proposal_pricing
    from app.proposal_service import create_proposal, proposal_for_job
    from app.rag_analyzer import get_use_case_map

    conversation = db.get(Conversation, job.conversation_id) if job.conversation_id else None
    if conversation is None or conversation.workflow_step != "REVISING":
        return  # sent already, accepted, rejected, handed off or opted out

    proposal = proposal_for_job(db, job.id)
    if proposal is None:
        base_id = job.payload.get("base_proposal_id")
        base = db.get(Proposal, uuid.UUID(str(base_id))) if base_id else None
        intake = current_intake_record(db, conversation)
        if base is None or intake is None:
            fail_over(db, job, reason="The proposal to revise was not found")
            return
        requests, dropped = revised_requests(base, job.payload)
        record = intake.model_copy(update={"specific_requests": requests})
        changes = list(job.payload.get("changes") or [])
        started = time.monotonic()
        llm = LLMClient()
        notes = list((conversation.collected_fields or {}).get("intake_notes") or [])
        notes.append(str(job.payload.get("message") or ""))
        catalog = ground(record)
        payload = build_agent_payload(record, notes, catalog)
        payload["previous_proposal"] = base.draft
        payload["requested_changes"] = changes
        audit: dict[str, Any] = {
            "rounds": [],
            "critic": [],
            "catalog_matches": [c["id"] for c in catalog],
            "revision_of": str(base.id),
            "requested_changes": changes,
            "dropped_requests": dropped,
            "added_requests": list(job.payload.get("new_requests") or []),
            "model": llm.settings.proposal_model or ("mock" if llm.settings.mock_llm else "default"),
            "attempt": job.attempts,
        }
        draft = devise_checked_draft(
            llm, payload, record, set(get_use_case_map()), audit, started, change_ids=[c["id"] for c in changes]
        )
        pricing = calculate_proposal_pricing(draft, record)
        audit["seconds"] = round(time.monotonic() - started, 1)
        proposal = create_proposal(db, conversation, job, record, draft, pricing, audit, ref=base.ref)

    if proposal.status != "READY":
        return
    _send_or_discard(db, conversation, proposal, job)


def fail_over(db: Session, job: Job, reason: str = "No proposal was ready by the deadline") -> None:
    """Hand the client to Angad with their intake, and tell the client. Idempotent."""
    from app.engine import _save_state_fields, current_intake_record, handoff_to_human
    from app.ingest import send_proactive_sms
    from app.intake import intake_summary

    waiting = WAITING_STEP.get(job.kind, "DRAFTING")
    conversation = db.get(Conversation, job.conversation_id) if job.conversation_id else None
    if conversation is None or conversation.workflow_step != waiting:
        return  # already sent, handed off, rejected, or restarted
    revising = job.kind == REVISE_PROPOSAL_JOB

    record = current_intake_record(db, conversation)
    notes = (conversation.collected_fields or {}).get("intake_notes") or []
    details = intake_summary(record) if record else "(no intake record found)"
    if notes:
        details += "\n\nClient messages:\n" + "\n".join(f"- {n}" for n in notes)
    if revising:
        changes = job.payload.get("changes") or []
        added = job.payload.get("new_requests") or []
        details = (
            f"The client asked to revise proposal {job.payload.get('base_ref', '')} "
            f"v{job.payload.get('base_version', '?')}. They wrote: {job.payload.get('message', '')}\n"
            + "".join(f"\n{c['id']}. {c['text']}" for c in changes)
            + "".join(f"\nNew request {r['id']}. {r['text']}" for r in added)
            + f"\n\n{details}"
        )
    if job.last_error:
        details += f"\n\nLast error: {job.last_error}"
    handoff_reason = "REVISION_FAILOVER" if revising else "PROPOSAL_FAILOVER"
    handoff_to_human(db, conversation, handoff_reason, f"{reason}.\n\n{details}")

    message = REVISION_FAILOVER_MESSAGE if revising else FAILOVER_MESSAGE
    _save_state_fields(conversation, {"pending_sms_prompt": message})
    db.commit()
    send_proactive_sms(db, conversation, message)  # checks the kill switch itself


def _gave_up(db: Session, job: Job) -> None:
    fail_over(db, job)


register_handler(DRAFT_PROPOSAL_JOB, _run_draft_proposal, on_give_up=_gave_up)
register_handler(REVISE_PROPOSAL_JOB, _run_revise_proposal, on_give_up=_gave_up)

"""Phase 3: everything after a proposal is sent. Negotiation, the scope lock, and closing.

States (``conversations.workflow_step``):
    PROPOSAL_SENT           the client has a proposal; waiting for Accept / changes / Not interested
    REVISING                a ``revise_proposal`` job is preparing the next version
    AWAITING_SCOPE_CONFIRM  the client tapped Accept; waiting for CONFIRM to lock Phase 1
    ACCEPTED                Phase 1 of one exact version is locked (``acceptances`` row); Angad emailed
    REJECTED                the client closed the request; ``can_send`` blocks every automated message

Buttons and exact words decide accept / decline / confirm without the AI. Free text is classified by
the AI (change, question, accept, reject or unclear). The AI never changes anything itself: changes
go through the same checked pipeline as the first proposal, and answers to questions are checked
for invented amounts and promises before they are sent.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Optional

import httpx
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import Acceptance, Conversation, Job, Proposal, utcnow
from app.engine import (
    REPLAY_COMMANDS,
    EngineTurnResult,
    _is_small_talk,
    _save_state_fields,
    _set_prompt,
    add_intake_note,
    greeting_message,
    handoff_to_human,
)
from app.llm_client import LLMClient
from app.notify import notify_owner
from app.proposal_agent import REVISE_PROPOSAL_JOB
from app.proposal_checks import check_answer
from app.proposal_service import (
    CHANGES_BUTTON,
    CLOSE_NO_BUTTON,
    CLOSE_YES_BUTTON,
    CONFIRM_BUTTON,
    PROPOSAL_BUTTONS,
    all_request_ids,
    build_proposal_url,
    content_hash,
    latest_proposal,
)
from app.rules import format_sms_auto, get_logger
from app.schemas import InboundMedia, ProposalDraft, ProposalPricing, ProposalReplyIntent
from app.worker import enqueue_job

logger = get_logger("angad_ai.negotiation")

NEGOTIATION_STEPS = frozenset({"PROPOSAL_SENT", "REVISING", "AWAITING_SCOPE_CONFIRM", "ACCEPTED", "REJECTED"})
# Where "Not interested" (confirmed) closes the request.
CLOSABLE_STEPS = frozenset({"AWAITING_INTAKE", "DRAFTING", "PROPOSAL_SENT", "REVISING", "AWAITING_SCOPE_CONFIRM"})
MAX_PROPOSAL_VERSIONS = 5  # a 6th version is not drafted automatically: Angad finalizes it
MAX_CHANGES = 5

PROPOSAL_OPTIONS_REPLY = (
    "Your proposal is here: {url} Reply Accept to go ahead, Request changes to change something, "
    "or Not interested to close it."
)
ASK_FOR_CHANGES_REPLY = "Sure! What would you like to change? Describe it in one message and I'll prepare an updated proposal."
REVISING_ACK = "On it! I'm updating your proposal now. You'll have the new version here within 30 minutes."
REVISING_REPLY = "Your updated proposal is being prepared and will arrive here shortly. Anything you add now is noted."
UNCLEAR_REPLY = (
    "Sorry, I didn't catch that. Reply Accept to go ahead, Request changes and describe them, or Not interested."
)
ANSWER_SUFFIX = " Reply Accept to go ahead, or Request changes."
QUESTION_FORWARDED_REPLY = (
    "Good question! I've passed it to Angad, who will reply to you directly. You can still Accept or Request changes."
)
SCOPE_CONFIRM_TEMPLATE = (
    "Great! Please confirm the Phase 1 scope of {ref} v{version}: {n} deliverables, {price} one-time build. "
    "Details: {url} Reply CONFIRM to lock it, or Request changes."
)
SCOPE_REMINDER = "To lock the Phase 1 scope, reply CONFIRM. Want something different? Reply Request changes."
KICKOFF_TEMPLATE = (
    "Confirmed! Phase 1 of {ref} v{version} is locked. Angad will send the contract and reach out within "
    "1 business day to kick off."
)
ACCEPTED_REPLY = "Your Phase 1 scope is locked and Angad will be in touch within 1 business day."
CLOSE_CONFIRM_REPLY = "Close your request? You won't get any more messages from us. Reply Yes, close it or No, keep it open."
CLOSED_REPLY = "Understood, I've closed your request and you won't hear from us again. If anything changes, message START."
KEPT_OPEN_REPLY = "Great, your request stays open."
REJECTED_REPLY = "Your earlier request is closed. Message START to begin a new one."
REVISION_LIMIT_REPLY = (
    "Thanks! You've had several versions already, so Angad will finalize the details with you personally."
)

_ACCEPT_WORDS = frozenset({"accept", "accepted", "i accept", "yes", "yes please", "let's go", "lets go", "go ahead"})
_DECLINE_WORDS = frozenset({"not interested", "no thanks", "no thank you", "decline", "reject"})
_CHANGES_WORDS = frozenset({"request changes", "changes", "change", "modify", "make changes"})
_CONFIRM_WORDS = frozenset({"confirm", "confirmed", "i confirm", "yes confirm", "yes, confirm", "confirm it"})
_CLOSE_YES_WORDS = frozenset({"yes, close it", "yes close it", "yes", "close it", "yes please", "close"})
_CLOSE_NO_WORDS = frozenset({"no, keep it open", "no keep it open", "no", "keep it open", "keep it", "keep open"})
_REOPEN_WORDS = frozenset({"start", "restart", "hi", "hello", "hey", "new proposal", "start again"})


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split()).strip(" .!")


def _reply(text: str, buttons: Optional[list[tuple[str, str]]] = None, llm_called: bool = False) -> EngineTurnResult:
    return EngineTurnResult(reply=format_sms_auto(text), llm_called=llm_called, buttons=list(buttons or []))


def _prompt(conversation: Conversation, text: str, buttons: Optional[list[tuple[str, str]]] = None,
            llm_called: bool = False) -> EngineTurnResult:
    """Reply and remember it, so DONE (and the web chat) can show it again."""
    reply = format_sms_auto(text)
    _set_prompt(conversation, reply)
    return EngineTurnResult(reply=reply, llm_called=llm_called, buttons=list(buttons or []))


def _replay(conversation: Conversation, buttons: Optional[list[tuple[str, str]]] = None) -> EngineTurnResult:
    prompt = (conversation.collected_fields or {}).get("pending_sms_prompt") or ""
    return _reply(prompt, buttons)


# ---------------------------------------------------------------------------------------------
# Closing (any active step): "Not interested" -> one-tap confirmation -> REJECTED
# ---------------------------------------------------------------------------------------------


def close_request(db: Session, conversation: Conversation) -> None:
    """REJECTED: stop every automated message. Pending drafts are cancelled; the sent proposal is
    marked REJECTED. Commits."""
    conversation.workflow_step = "REJECTED"
    _save_state_fields(conversation, {"close_pending": False, "awaiting_change_details": False})
    db.execute(
        update(Job)
        .where(Job.conversation_id == conversation.id, Job.status == "queued")
        .values(status="cancelled", last_error="Cancelled: the client closed the request")
    )
    for proposal in db.scalars(
        select(Proposal).where(Proposal.conversation_id == conversation.id, Proposal.status.in_(("SENT", "READY")))
    ):
        proposal.status = "REJECTED" if proposal.status == "SENT" else "DISCARDED"
    db.commit()
    logger.info(
        "Client closed the request",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": "REJECTED",
            "event": "request_rejected",
            "llm_called": False,
        },
    )


def _ask_to_close(db: Session, conversation: Conversation) -> EngineTurnResult:
    _save_state_fields(conversation, {"close_pending": True})
    db.commit()
    return _reply(CLOSE_CONFIRM_REPLY, [CLOSE_YES_BUTTON, CLOSE_NO_BUTTON])


def close_confirmation_turn(
    db: Session, conversation: Conversation, inbound_text: str
) -> Optional[EngineTurnResult]:
    """Handles "Not interested" and its confirmation in any active step. None = not about closing."""
    if conversation.workflow_step not in CLOSABLE_STEPS:
        return None
    text = _norm(inbound_text)
    if (conversation.collected_fields or {}).get("close_pending"):
        if text in _CLOSE_YES_WORDS:
            close_request(db, conversation)
            _set_prompt(conversation, CLOSED_REPLY)
            db.commit()
            return _reply(CLOSED_REPLY)
        _save_state_fields(conversation, {"close_pending": False})
        db.commit()
        if text in _CLOSE_NO_WORDS:
            return _reply(KEPT_OPEN_REPLY, _buttons_for(conversation))
        return None  # anything else: carry on as a normal message
    if text in _DECLINE_WORDS:
        return _ask_to_close(db, conversation)
    return None


def _buttons_for(conversation: Conversation) -> list[tuple[str, str]]:
    if conversation.workflow_step == "PROPOSAL_SENT":
        return PROPOSAL_BUTTONS
    if conversation.workflow_step == "AWAITING_SCOPE_CONFIRM":
        return [CONFIRM_BUTTON, CHANGES_BUTTON]
    return []


# ---------------------------------------------------------------------------------------------
# Accept -> CONFIRM -> ACCEPTED (the scope lock)
# ---------------------------------------------------------------------------------------------


def _money(amount: int) -> str:
    return f"${amount:,}"


def offer_scope(db: Session, conversation: Conversation, proposal: Proposal) -> EngineTurnResult:
    draft = ProposalDraft.model_validate(proposal.draft)
    pricing = ProposalPricing.model_validate(proposal.pricing)
    conversation.workflow_step = "AWAITING_SCOPE_CONFIRM"
    _save_state_fields(conversation, {"scope_proposal_id": str(proposal.id), "awaiting_change_details": False})
    text = SCOPE_CONFIRM_TEMPLATE.format(
        ref=proposal.ref,
        version=proposal.version,
        n=len(draft.phase1_deliverables),
        price=_money(pricing.phase1_build_usd),
        url=build_proposal_url(proposal),
    )
    result = _prompt(conversation, text, [CONFIRM_BUTTON, CHANGES_BUTTON])
    db.commit()
    return result


def lock_scope(
    db: Session, conversation: Conversation, message_sid: str, settings: Optional[Settings] = None
) -> EngineTurnResult:
    """Record exactly what was agreed, mark the version ACCEPTED, tell Angad. Commits."""
    cfg = settings or get_settings()
    offered_id = (conversation.collected_fields or {}).get("scope_proposal_id")
    proposal = db.get(Proposal, uuid.UUID(offered_id)) if offered_id else None
    current = latest_proposal(db, conversation.id)
    if proposal is None or current is None or proposal.id != current.id or proposal.status != "SENT":
        # The offer is stale (e.g. a newer version arrived): offer the current one instead.
        return offer_scope(db, conversation, current) if current else _reply(UNCLEAR_REPLY)
    if content_hash(proposal.requests, proposal.draft, proposal.pricing) != proposal.content_hash:
        _, reply = handoff_to_human(
            db, conversation, "SCOPE_LOCK_FAILED",
            f"Proposal {proposal.ref} v{proposal.version} no longer matches its stored hash; not locked.",
        )
        return EngineTurnResult(reply=reply, llm_called=False, handed_off=True, handoff_reason="SCOPE_LOCK_FAILED")

    now = utcnow()
    db.add(
        Acceptance(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            proposal_id=proposal.id,
            version=proposal.version,
            content_hash=proposal.content_hash,
            confirm_message_sid=message_sid,
            confirmed_at=now,
        )
    )
    proposal.status = "ACCEPTED"
    conversation.workflow_step = "ACCEPTED"
    kickoff = format_sms_auto(KICKOFF_TEMPLATE.format(ref=proposal.ref, version=proposal.version))
    _save_state_fields(conversation, {"pending_sms_prompt": kickoff, "accepted_at": now.isoformat()})

    draft = ProposalDraft.model_validate(proposal.draft)
    pricing = ProposalPricing.model_validate(proposal.pricing)
    deliverables = "\n".join(f"- {d}" for d in draft.phase1_deliverables)
    notify_owner(
        db,
        f"Proposal accepted: {proposal.business_name or 'client'} ({proposal.ref} v{proposal.version})",
        "A client confirmed the Phase 1 scope. Next: send the contract and kick off.\n\n"
        f"Proposal: {build_proposal_url(proposal, cfg)}\n"
        f"Phase 1 build: {_money(pricing.phase1_build_usd)} (all phases {_money(pricing.total_build_usd)})\n"
        f"Running costs: about {_money(pricing.monthly_low_usd)}-{_money(pricing.monthly_high_usd)}/month\n\n"
        f"Phase 1 deliverables:\n{deliverables}\n\n"
        f"Client phone: {conversation.phone_masked}\nLocked at: {now.isoformat()} (hash {proposal.content_hash[:12]})\n"
        f"Conversation ID: {conversation.id}",
        conversation=conversation,
    )
    db.commit()
    logger.info(
        "Phase 1 scope locked",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": "ACCEPTED",
            "event": "scope_locked",
            "detail": f"ref={proposal.ref} v{proposal.version}",
            "llm_called": False,
        },
    )
    return _reply(kickoff)


def _scope_confirm_turn(
    db: Session, conversation: Conversation, inbound_text: str, media: Optional[InboundMedia],
    message_sid: str, cfg: Settings, llm_client: Optional[LLMClient],
) -> EngineTurnResult:
    text = _norm(inbound_text)
    if media is None and inbound_text.strip().upper() in REPLAY_COMMANDS:
        return _replay(conversation, [CONFIRM_BUTTON, CHANGES_BUTTON])
    if text in _CONFIRM_WORDS:
        return lock_scope(db, conversation, message_sid, cfg)
    if text in _CHANGES_WORDS:
        conversation.workflow_step = "PROPOSAL_SENT"
        _save_state_fields(conversation, {"awaiting_change_details": True})
        db.commit()
        return _reply(ASK_FOR_CHANGES_REPLY)
    if media is not None or text in _ACCEPT_WORDS or _is_small_talk(text):
        return _reply(SCOPE_REMINDER, [CONFIRM_BUTTON, CHANGES_BUTTON])
    # A real message (a change or a question): handle it as a reply to the proposal.
    conversation.workflow_step = "PROPOSAL_SENT"
    db.commit()
    return _proposal_sent_turn(db, conversation, inbound_text, media, cfg, llm_client)


# ---------------------------------------------------------------------------------------------
# Changes -> REVISING -> next version
# ---------------------------------------------------------------------------------------------


def _next_request_ids(db: Session, conversation_id: uuid.UUID, count: int) -> list[str]:
    used = [int(m.group(1)) for rid in all_request_ids(db, conversation_id) if (m := re.fullmatch(r"R(\d+)", rid))]
    start = max(used, default=0) + 1
    return [f"R{start + i}" for i in range(count)]


def start_revision(
    db: Session,
    conversation: Conversation,
    proposal: Proposal,
    intent: ProposalReplyIntent,
    message: str,
    cfg: Settings,
) -> EngineTurnResult:
    """Queue the next version. Commits."""
    if proposal.version >= MAX_PROPOSAL_VERSIONS:
        _, _ = handoff_to_human(
            db, conversation, "REVISION_LIMIT",
            f"Proposal {proposal.ref} has {proposal.version} versions; the client asked for more changes: {message}\n\n"
            f"Latest version: {build_proposal_url(proposal, cfg)}",
        )
        return EngineTurnResult(
            reply=format_sms_auto(REVISION_LIMIT_REPLY), llm_called=True, handed_off=True, handoff_reason="REVISION_LIMIT"
        )

    known = {str(r.get("id")) for r in proposal.requests or []}
    drops = [r for r in dict.fromkeys(intent.drop_requests) if r in known]
    new_texts = [t.strip()[:400] for t in intent.new_requests if t.strip()][:MAX_CHANGES]
    change_texts = [t.strip()[:300] for t in intent.changes if t.strip()][:MAX_CHANGES]
    if not (drops or new_texts or change_texts):
        change_texts = [message.strip()[:300]]
    new_requests = [
        {"id": rid, "text": text, "source": "message"}
        for rid, text in zip(_next_request_ids(db, conversation.id, len(new_texts)), new_texts)
    ]
    changes = [{"id": f"C{i}", "text": text} for i, text in enumerate(change_texts, start=1)]
    enqueue_job(
        db,
        REVISE_PROPOSAL_JOB,
        {
            "base_proposal_id": str(proposal.id),
            "base_ref": proposal.ref,
            "base_version": proposal.version,
            "changes": changes,
            "new_requests": new_requests,
            "drop_requests": drops,
            "message": message.strip()[:1000],
        },
        conversation=conversation,
        deadline_minutes=cfg.proposal_deadline_min,
    )
    conversation.workflow_step = "REVISING"
    _save_state_fields(conversation, {"awaiting_change_details": False})
    result = _prompt(conversation, REVISING_ACK, llm_called=True)
    db.commit()
    logger.info(
        "Revision queued",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": "REVISING",
            "event": "revision_queued",
            "detail": f"ref={proposal.ref} from v{proposal.version} changes={len(changes)} "
            f"new={len(new_requests)} dropped={len(drops)}",
            "llm_called": True,
        },
    )
    return result


# ---------------------------------------------------------------------------------------------
# PROPOSAL_SENT: accept, changes, questions
# ---------------------------------------------------------------------------------------------


def _proposal_context(proposal: Proposal, message: str) -> dict[str, Any]:
    """What the classifier sees: the proposal as sent (with prices) and the client's reply."""
    draft = ProposalDraft.model_validate(proposal.draft)
    pricing = ProposalPricing.model_validate(proposal.pricing)
    answers = {c.request_id: c.model_dump(exclude={"request_id"}) for c in draft.request_coverage}
    return {
        "proposal": {
            "version": proposal.version,
            "use_cases": [
                {"ref": u.ref, "name": u.name, "phase": u.phase, "how_it_works": u.how_it_works,
                 "integrations": u.integrations, "answers_requests": u.addresses_requests}
                for u in draft.use_cases
            ],
            "requests": [
                {"id": r.get("id"), "text": r.get("text"),
                 **answers.get(r.get("id"), {"status": None})}
                for r in proposal.requests or []
            ],
            "phase1_deliverables": draft.phase1_deliverables,
            "constraints": draft.constraints,
            "assumptions": draft.assumptions,
            "prices": {
                "phase1_build": _money(pricing.phase1_build_usd),
                "all_phases_build": _money(pricing.total_build_usd),
                "running_costs_per_month": f"{_money(pricing.monthly_low_usd)}-{_money(pricing.monthly_high_usd)}",
                "support_retainer_per_month": _money(pricing.monthly_retainer_usd),
            },
        },
        "client_message": message,
    }


def _classify(llm: LLMClient, context: dict[str, Any]) -> Optional[ProposalReplyIntent]:
    try:
        return llm.classify_proposal_reply(context)
    except (httpx.HTTPError, ValidationError, ValueError, RuntimeError, KeyError) as exc:
        logger.warning(
            "Reply classification failed; treating the message as a change request",
            extra={"event": "reply_classify_failed", "detail": type(exc).__name__, "llm_called": True},
        )
        return None


def _answer_question(
    db: Session, conversation: Conversation, proposal: Proposal, question: str, intent: ProposalReplyIntent,
    context: dict[str, Any],
) -> EngineTurnResult:
    allowed = str(context["proposal"]["prices"])
    answer = " ".join(intent.answer.split())
    if answer and not check_answer(answer, allowed):
        # Replies are capped at 160 characters, or 320 with a link (format_sms_auto). Never cut an
        # answer, since a truncated condition can reverse its meaning: send it whole when it fits,
        # otherwise point to the proposal. A valid answer is never forwarded to the owner.
        url = build_proposal_url(proposal)
        for text in (answer + ANSWER_SUFFIX, answer):
            if len(text) <= 160:
                return _reply(text, PROPOSAL_BUTTONS, llm_called=True)
        if len(f"{answer} {url}") <= 320:
            return _reply(f"{answer} {url}", PROPOSAL_BUTTONS, llm_called=True)
        return _reply(f"Good question. The full answer is in your proposal: {url}", PROPOSAL_BUTTONS, llm_called=True)
    notify_owner(
        db,
        f"Client question: {proposal.business_name or 'client'} ({proposal.ref} v{proposal.version})",
        f"The client asked a question the proposal does not answer:\n\n{question}\n\n"
        f"Proposal: {build_proposal_url(proposal)}\nClient phone: {conversation.phone_masked}\n"
        f"Conversation ID: {conversation.id}\n\nReply to them directly; the automated flow continues.",
        conversation=conversation,
    )
    db.commit()
    return _reply(QUESTION_FORWARDED_REPLY, PROPOSAL_BUTTONS, llm_called=True)


def _proposal_sent_turn(
    db: Session, conversation: Conversation, inbound_text: str, media: Optional[InboundMedia],
    cfg: Settings, llm_client: Optional[LLMClient],
) -> EngineTurnResult:
    proposal = latest_proposal(db, conversation.id)
    if proposal is None:
        _, reply = handoff_to_human(db, conversation, "PROPOSAL_MISSING", "No proposal found for a PROPOSAL_SENT client.")
        return EngineTurnResult(reply=reply, llm_called=False, handed_off=True, handoff_reason="PROPOSAL_MISSING")
    raw = (inbound_text or "").strip()
    text = _norm(raw)
    state = conversation.collected_fields or {}

    if media is None and raw.upper() in REPLAY_COMMANDS:
        return _replay(conversation, PROPOSAL_BUTTONS)
    if media is not None:
        return _reply("Thanks! Please describe the change you'd like in a message, and I'll update your proposal.")
    if text in _ACCEPT_WORDS:
        return offer_scope(db, conversation, proposal)
    if text in _CHANGES_WORDS:
        _save_state_fields(conversation, {"awaiting_change_details": True})
        db.commit()
        return _reply(ASK_FOR_CHANGES_REPLY)
    waiting_for_details = bool(state.get("awaiting_change_details"))
    if not waiting_for_details and _is_small_talk(text):
        return _reply(PROPOSAL_OPTIONS_REPLY.format(url=build_proposal_url(proposal)), PROPOSAL_BUTTONS)

    context = _proposal_context(proposal, raw[:1000])
    intent = _classify(llm_client or LLMClient(cfg), context)
    if intent is None:
        intent = ProposalReplyIntent(kind="change", changes=[raw[:300]])
    if waiting_for_details and intent.kind in ("question", "unclear"):
        intent = ProposalReplyIntent(kind="change", changes=[raw[:300]])

    if intent.kind == "accept":
        return offer_scope(db, conversation, proposal)
    if intent.kind == "reject":
        return _ask_to_close(db, conversation)
    if intent.kind == "question":
        return _answer_question(db, conversation, proposal, raw, intent, context)
    if intent.kind == "change":
        return start_revision(db, conversation, proposal, intent, raw, cfg)
    return _reply(UNCLEAR_REPLY, PROPOSAL_BUTTONS, llm_called=True)


# ---------------------------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------------------------


def negotiation_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    media: Optional[InboundMedia],
    *,
    message_sid: str,
    settings: Settings,
    llm_client: Optional[LLMClient],
) -> EngineTurnResult:
    step = conversation.workflow_step
    raw = (inbound_text or "").strip()

    if step == "PROPOSAL_SENT":
        return _proposal_sent_turn(db, conversation, raw, media, settings, llm_client)

    if step == "AWAITING_SCOPE_CONFIRM":
        return _scope_confirm_turn(db, conversation, raw, media, message_sid, settings, llm_client)

    if step == "REVISING":
        if media is None and raw.upper() in REPLAY_COMMANDS:
            return _replay(conversation)
        add_intake_note(conversation, raw)
        db.commit()
        return _reply(REVISING_REPLY)

    if step == "ACCEPTED":
        if media is None and raw.upper() in REPLAY_COMMANDS:
            return _replay(conversation)
        return _reply(ACCEPTED_REPLY)

    # REJECTED: a returning client can start over; nothing else is sent.
    if media is None and _norm(raw) in _REOPEN_WORDS:
        conversation.workflow_step = "AWAITING_INTAKE"
        _save_state_fields(conversation, {"close_pending": False, "intake_missing": []})
        greeting = greeting_message(conversation, settings)
        _set_prompt(conversation, greeting)
        db.commit()
        return _reply(greeting)
    return _reply(REJECTED_REPLY)

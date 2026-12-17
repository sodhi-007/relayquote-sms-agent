"""Conversation state machine for Angad AI Services client onboarding.

States (``conversations.workflow_step``):
    INITIAL_CONTACT  new conversation, nothing sent yet
    AWAITING_INTAKE  greeting sent; waiting for the form, a template file or a detailed message
    DRAFTING         intake complete; a ``draft_proposal`` job is preparing the proposal
    HANDED_OFF       Angad has taken over (client asked, or the proposal agent fell back)

Consent (STOP/START) is handled before this module runs, in app/ingest.py. Deterministic Python
owns every transition; the AI only extracts intake details from free text and documents.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import Settings, get_settings
from app.db import Conversation, Handoff, IntakeDocument, utcnow
from app.intake import (
    describe_missing,
    looks_like_intake,
    merge_intake,
    missing_fields,
)
from app.intake_docs import MAX_TEXT_CHARS, UnsupportedDocument, document_kind
from app.intake_jobs import READ_INTAKE_FILE_JOB
from app.llm_client import LLMClient
from app.notify import notify_owner
from app.proposal_agent import DRAFT_PROPOSAL_JOB
from app.rules import detect_handoff_intent, format_sms, format_sms_auto, get_logger
from app.schemas import ExtractedIntake, InboundMedia, IntakeRecord, IntakeSource, RequestSource
from app.worker import enqueue_job

logger = get_logger("angad_ai.engine")

ACTIVE_FOLLOWUP_STEPS: tuple[str, ...] = ("AWAITING_INTAKE",)
KNOWN_STEPS = frozenset({"INITIAL_CONTACT", "AWAITING_INTAKE", "DRAFTING", "PROPOSAL_SENT", "HANDED_OFF"})
REPLAY_COMMANDS = frozenset({"DONE", "SUBMITTED", "READY", "NEXT", "STATUS"})
MAX_NOTES = 20
MAX_NOTE_CHARS = 1000

ACK_MESSAGE = (
    "Got it, thanks! I'm preparing your tailored AI proposal now. You'll have it here within 30 minutes."
)
DRAFTING_REPLY = (
    "Your proposal is being prepared and will arrive here shortly. Anything you add now is noted."
)
FILE_RECEIVED_REPLY = "Thanks, I've received your file and I'm reading it now. I'll reply here in a minute."
HANDED_OFF_REPLY = "Your thread is already with Angad, who will reach out directly shortly. Reply STOP to opt out."

_HANDOFF_REPLIES: dict[str, str] = {
    "CUSTOMER_REQUESTED_HUMAN": (
        "No problem! I've looped in Angad directly and he will reach out shortly. Reply STOP to opt out."
    ),
    "CUSTOMER_FRUSTRATED": (
        "Sorry for the friction. I've escalated your thread directly to Angad who will follow up shortly. Reply STOP to opt out."
    ),
    "PROPOSAL_ACCEPTED": (
        "Wonderful, thank you! Angad will confirm the Phase 1 scope with you and send the contract within 1 business day."
    ),
    "PROPOSAL_CHANGES": (
        "Thanks, noted! Angad will update your proposal with these changes and get back to you personally."
    ),
    "PROPOSAL_DECLINED": (
        "Understood, thank you for considering Angad AI Services. If anything changes, just message here."
    ),
}

# Phase 2 interim: replies to a sent proposal go to Angad. Phase 3 automates revisions,
# the scope lock and the rejection kill switch.
_ACCEPT_WORDS = frozenset({"accept", "accepted", "i accept", "yes", "yes please", "let's go", "lets go", "go ahead"})
_DECLINE_WORDS = frozenset({"not interested", "no thanks", "no thank you", "decline", "reject"})
_CHANGES_WORDS = frozenset({"request changes", "changes", "change", "modify"})
ASK_FOR_CHANGES_REPLY = "Sure! What would you like to change? Describe it in one message and I'll pass it on."
# Greetings and acknowledgements after the proposal: remind the client of the options, no handoff.
_SMALL_TALK_WORDS = frozenset(
    "hi hello hey hiya yo there thanks thank you thx ty ok okay k cool great nice good morning afternoon "
    "evening got it received seen sure alright how are hmm".split()
)
PROPOSAL_OPTIONS_REPLY = (
    "Your proposal is here: {url} Reply Accept to go ahead, Request changes to change something, "
    "or Not interested to close it."
)


def _is_small_talk(normalized: str) -> bool:
    """A greeting, a thank-you, or a message too short to act on (at most 2 words)."""
    words = [w.strip("?!.,'") for w in normalized.split()]
    words = [w for w in words if w]
    return not words or len(words) <= 2 or all(w in _SMALL_TALK_WORDS for w in words)

_UNSUPPORTED_FILE_REPLIES: dict[str, str] = {
    "type": "Sorry, I can only read Excel, Word, PDF, CSV or text files. Please resend it in one of those, or use the form: {form}",
    "too_large": "Sorry, that file is over 10 MB. Please send a smaller file, or use the form: {form}",
    "no_text": "Sorry, I couldn't find any text in that file (it may be a scan). Please send the filled template, or use the form: {form}",
    "unreadable": "Sorry, I couldn't open that file. Please check it isn't password-protected and resend it, or use the form: {form}",
    "image": "Thanks! I can't read photos yet. Please send the filled template as an Excel, Word or PDF file, or use the form: {form}",
}


@dataclass
class EngineTurnResult:
    reply: str
    llm_called: bool
    handed_off: bool = False
    handoff_reason: Optional[str] = None


# ---------------------------------------------------------------------------------------------
# URLs and messages
# ---------------------------------------------------------------------------------------------


def build_intake_url(token: str, settings: Optional[Settings] = None) -> str:
    cfg = settings or get_settings()
    return f"{cfg.effective_public_base_url}/intake/{token}"


def build_template_url(settings: Optional[Settings] = None) -> str:
    cfg = settings or get_settings()
    return f"{cfg.effective_public_base_url}/static/intake-template.xlsx"


def build_quote_url(token: str, settings: Optional[Settings] = None) -> str:
    """Legacy quote pages from the earlier instant-quote flow stay reachable."""
    cfg = settings or get_settings()
    return f"{cfg.effective_public_base_url}/quote/{token}"


def ensure_intake_token(conversation: Conversation) -> str:
    """The intake form token reuses the conversations.form_token column."""
    if not conversation.form_token:
        conversation.form_token = secrets.token_urlsafe(12)
    return conversation.form_token


def greeting_message(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    form = build_intake_url(ensure_intake_token(conversation), settings)
    return format_sms_auto(
        "Hi from Angad AI Services! Get a tailored AI proposal within 30 min: "
        f"fill this form {form} or send this template back here {build_template_url(settings)} "
        "Reply STOP to opt out."
    )


def intake_reminder(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    form = build_intake_url(ensure_intake_token(conversation), settings)
    return format_sms_auto(
        f"To prepare your proposal I need your business details. Fill the form: {form} "
        f"or send the template back here: {build_template_url(settings)}"
    )


def missing_fields_message(
    conversation: Conversation, fields: list[str], settings: Optional[Settings] = None
) -> str:
    form = build_intake_url(ensure_intake_token(conversation), settings)
    return format_sms_auto(
        f"Thanks! To build your proposal I still need {describe_missing(fields)}. "
        f"Reply here or use the form: {form}"
    )


def unsupported_file_message(
    conversation: Conversation, reason: str, settings: Optional[Settings] = None
) -> str:
    form = build_intake_url(ensure_intake_token(conversation), settings)
    template = _UNSUPPORTED_FILE_REPLIES.get(reason, _UNSUPPORTED_FILE_REPLIES["unreadable"])
    return format_sms_auto(template.format(form=form))


# ---------------------------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------------------------


def _save_state_fields(conversation: Conversation, updates: dict[str, Any]) -> None:
    merged = dict(conversation.collected_fields or {})
    merged.update(updates)
    conversation.collected_fields = merged
    flag_modified(conversation, "collected_fields")
    conversation.updated_at = utcnow()


def _set_prompt(conversation: Conversation, prompt: str) -> None:
    """Remember the latest prompt so DONE can replay it if a proactive send never arrived."""
    _save_state_fields(conversation, {"pending_sms_prompt": prompt})


def add_intake_note(conversation: Conversation, text: str) -> None:
    """Keep the client's chat messages for the proposal agent, capped in count and size."""
    note = (text or "").strip()[:MAX_NOTE_CHARS]
    if not note:
        return
    notes = list((conversation.collected_fields or {}).get("intake_notes") or [])
    notes.append(note)
    _save_state_fields(conversation, {"intake_notes": notes[-MAX_NOTES:]})


def latest_intake(db: Session, conversation: Conversation) -> Optional[IntakeDocument]:
    return db.scalar(
        select(IntakeDocument)
        .where(IntakeDocument.conversation_id == conversation.id)
        .order_by(IntakeDocument.received_at.desc())
        .limit(1)
    )


def current_intake_record(db: Session, conversation: Conversation) -> Optional[IntakeRecord]:
    doc = latest_intake(db, conversation)
    return IntakeRecord.model_validate(doc.intake_record) if doc else None


def _latest_handoff_reason(db: Session, conversation_id: Any) -> Optional[str]:
    row = db.scalar(
        select(Handoff)
        .where(Handoff.conversation_id == conversation_id)
        .order_by(Handoff.created_at.desc())
        .limit(1)
    )
    return row.reason if row else None


def handoff_to_human(
    db: Session,
    conversation: Conversation,
    reason: str,
    summary: str,
) -> tuple[Handoff, str]:
    """Move to HANDED_OFF, record why, email Angad, and return the client-facing reply."""
    conversation.workflow_step = "HANDED_OFF"
    conversation.updated_at = utcnow()

    full_summary = f"Reason: {reason}\nPhone: {conversation.phone_masked}\n\n{summary}"
    handoff = Handoff(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        reason=reason,
        summary=full_summary,
    )
    db.add(handoff)
    notify_owner(
        db,
        f"Client handoff: {reason}",
        f"A client conversation needs you.\n\n{full_summary}\n\nConversation ID: {conversation.id}",
        conversation=conversation,
    )
    db.commit()

    template = _HANDOFF_REPLIES.get(
        reason,
        "I've routed your inquiry directly to Angad, who will follow up shortly. Reply STOP to opt out.",
    )
    return handoff, format_sms(template, max_len=160)


# ---------------------------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------------------------


def start_drafting(db: Session, conversation: Conversation, settings: Optional[Settings] = None) -> str:
    """Intake is complete: acknowledge and queue the proposal job (deadline = fallback to Angad)."""
    cfg = settings or get_settings()
    conversation.workflow_step = "DRAFTING"
    _save_state_fields(
        conversation,
        {"intake_missing": [], "pending_sms_prompt": ACK_MESSAGE, "drafting_started_at": utcnow().isoformat()},
    )
    enqueue_job(
        db,
        DRAFT_PROPOSAL_JOB,
        conversation=conversation,
        deadline_minutes=cfg.proposal_deadline_min,
    )
    return ACK_MESSAGE


def apply_intake(
    db: Session,
    conversation: Conversation,
    *,
    extracted: ExtractedIntake,
    source: IntakeSource,
    request_source: RequestSource,
    text: str = "",
    mime_type: Optional[str] = None,
    sha256: Optional[str] = None,
    settings: Optional[Settings] = None,
) -> str:
    """Merge new details into the intake record, save it, then ask for what's missing or start
    drafting. Returns the reply for the client. Commits."""
    cfg = settings or get_settings()
    merged = merge_intake(current_intake_record(db, conversation), extracted, request_source)
    missing = missing_fields(merged)
    db.add(
        IntakeDocument(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            source=source,
            mime_type=mime_type,
            sha256=sha256,
            extracted_text=(text or "")[:MAX_TEXT_CHARS],
            intake_record=merged.model_dump(),
            missing_fields=missing,
            received_at=utcnow(),
        )
    )
    if missing:
        reply = missing_fields_message(conversation, missing, cfg)
        _save_state_fields(conversation, {"intake_missing": missing, "pending_sms_prompt": reply})
    else:
        reply = start_drafting(db, conversation, cfg)
    db.commit()

    logger.info(
        "Intake updated",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": conversation.workflow_step,
            "event": "intake_updated",
            "detail": f"source={source} missing={len(missing)} requests={len(merged.specific_requests)}",
            "llm_called": source != "form",
        },
    )
    return reply


def _handle_media(
    db: Session, conversation: Conversation, media: InboundMedia, cfg: Settings
) -> EngineTurnResult:
    if media.kind == "image":
        reply = unsupported_file_message(conversation, "image", cfg)
    else:
        try:
            document_kind(media.mime_type, media.filename)
        except UnsupportedDocument as exc:
            reply = unsupported_file_message(conversation, exc.reason, cfg)
        else:
            enqueue_job(
                db,
                READ_INTAKE_FILE_JOB,
                {"media_id": media.media_id, "mime_type": media.mime_type, "filename": media.filename},
                conversation=conversation,
                max_attempts=3,
            )
            reply = FILE_RECEIVED_REPLY
    db.commit()
    return EngineTurnResult(reply=reply, llm_called=False)


def _intake_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    media: Optional[InboundMedia],
    cfg: Settings,
    llm_client: Optional[LLMClient],
) -> EngineTurnResult:
    """AWAITING_INTAKE: accept a file, a detailed message, or an answer to missing fields."""
    if media is not None:
        return _handle_media(db, conversation, media, cfg)

    text = (inbound_text or "").strip()
    state = dict(conversation.collected_fields or {})
    if text.upper() in REPLAY_COMMANDS:
        prompt = state.get("pending_sms_prompt") or intake_reminder(conversation, cfg)
        db.commit()
        return EngineTurnResult(reply=format_sms_auto(prompt), llm_called=False)

    asked = list(state.get("intake_missing") or [])
    if asked or looks_like_intake(text):
        extracted = (llm_client or LLMClient(cfg)).extract_intake(text, asked)
        reply = apply_intake(
            db,
            conversation,
            extracted=extracted,
            source="text",
            request_source="message",
            text=text,
            settings=cfg,
        )
        return EngineTurnResult(reply=reply, llm_called=True)

    add_intake_note(conversation, text)
    reply = intake_reminder(conversation, cfg)
    _set_prompt(conversation, reply)
    db.commit()
    return EngineTurnResult(reply=reply, llm_called=False)


# ---------------------------------------------------------------------------------------------
# Follow-ups and START
# ---------------------------------------------------------------------------------------------


def build_followup_nudge(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    """Polite reminder for a client who went quiet before sending their intake."""
    if conversation.form_token:
        form = build_intake_url(conversation.form_token, settings)
        return format_sms_auto(
            f"Checking in from Angad AI Services! Send your business details to get your tailored AI proposal: {form}"
        )
    return format_sms(
        "Checking in from Angad AI Services! Reply anytime to get your tailored AI proposal.", max_len=160
    )


def build_opt_in_resume_reply(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    """Deterministic reply when a client texts START after opting out."""
    step = conversation.workflow_step
    if step == "HANDED_OFF":
        return format_sms("Welcome back! Your inquiry is with Angad, who will follow up shortly.", max_len=160)
    if step == "DRAFTING":
        return format_sms("Welcome back! Your proposal is being prepared and will arrive here shortly.", max_len=160)
    if step == "AWAITING_INTAKE":
        return format_sms_auto("Welcome back! " + intake_reminder(conversation, settings))
    if step == "PROPOSAL_SENT":
        token = (conversation.collected_fields or {}).get("proposal_token")
        if token:
            cfg = settings or get_settings()
            return format_sms_auto(f"Welcome back! Your AI proposal is here: {cfg.effective_public_base_url}/proposal/{token}")
    return format_sms(
        "Welcome back to Angad AI Services! Say hi to get started on your tailored AI proposal.", max_len=160
    )


# ---------------------------------------------------------------------------------------------
# Turn dispatch
# ---------------------------------------------------------------------------------------------


def _proposal_reply_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    media: Optional[InboundMedia],
) -> EngineTurnResult:
    """PROPOSAL_SENT (Phase 2 interim): replay on DONE; small talk gets the options; accept, decline or changes go to Angad."""
    from app.proposal_service import build_proposal_url, latest_proposal

    text = (inbound_text or "").strip()
    if media is None and text.upper() in REPLAY_COMMANDS:
        prompt = (conversation.collected_fields or {}).get("pending_sms_prompt") or ""
        return EngineTurnResult(reply=format_sms_auto(prompt), llm_called=False)

    normalized = " ".join(text.lower().split()).strip(" .!")
    if media is None and normalized in _CHANGES_WORDS:
        return EngineTurnResult(reply=ASK_FOR_CHANGES_REPLY, llm_called=False)

    proposal = latest_proposal(db, conversation.id)
    if normalized in _ACCEPT_WORDS:
        reason = "PROPOSAL_ACCEPTED"
    elif normalized in _DECLINE_WORDS:
        reason = "PROPOSAL_DECLINED"
    elif media is None and _is_small_talk(normalized):
        url = build_proposal_url(proposal) if proposal else ""
        return EngineTurnResult(reply=format_sms_auto(PROPOSAL_OPTIONS_REPLY.format(url=url)), llm_called=False)
    else:
        reason = "PROPOSAL_CHANGES"
    reference = (
        f"Proposal {proposal.ref} v{proposal.version}: {build_proposal_url(proposal)}" if proposal else "No proposal found"
    )
    if media is not None:
        text = f"[sent a {media.kind}] {text}".strip()
    _, reply = handoff_to_human(db, conversation, reason, f"{reference}\n\nClient wrote: {text or '(no text)'}")
    return EngineTurnResult(reply=reply, llm_called=False, handed_off=True, handoff_reason=reason)


def process_conversation_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    *,
    media: Optional[InboundMedia] = None,
    settings: Optional[Settings] = None,
    llm_client: Optional[LLMClient] = None,
) -> EngineTurnResult:
    """Execute one deterministic state-machine turn for an OPTED_IN conversation."""
    cfg = settings or get_settings()
    step = conversation.workflow_step

    if step == "HANDED_OFF":
        return EngineTurnResult(
            reply=format_sms(HANDED_OFF_REPLY, max_len=160),
            llm_called=False,
            handed_off=True,
            handoff_reason=_latest_handoff_reason(db, conversation.id),
        )

    det_handoff = detect_handoff_intent(inbound_text)
    if det_handoff is not None:
        reason, summary = det_handoff
        _, reply = handoff_to_human(db, conversation, reason, summary)
        return EngineTurnResult(reply=reply, llm_called=False, handed_off=True, handoff_reason=reason)

    if step not in KNOWN_STEPS:
        # Conversations from the earlier instant-quote flow restart with the new intake.
        step = "INITIAL_CONTACT"

    if step == "INITIAL_CONTACT":
        conversation.workflow_step = "AWAITING_INTAKE"
        greeting = greeting_message(conversation, cfg)
        _set_prompt(conversation, greeting)
        if media is None and not looks_like_intake(inbound_text):
            db.commit()
            return EngineTurnResult(reply=greeting, llm_called=False)
        # A first message that already carries a file or the business details is used directly.
        return _intake_turn(db, conversation, inbound_text, media, cfg, llm_client)

    if step == "AWAITING_INTAKE":
        return _intake_turn(db, conversation, inbound_text, media, cfg, llm_client)

    if step == "PROPOSAL_SENT":
        return _proposal_reply_turn(db, conversation, inbound_text, media)

    # DRAFTING: keep everything the client adds for the proposal agent.
    text = (inbound_text or "").strip()
    if media is None and text.upper() in REPLAY_COMMANDS:
        prompt = (conversation.collected_fields or {}).get("pending_sms_prompt") or DRAFTING_REPLY
        return EngineTurnResult(reply=format_sms_auto(prompt), llm_called=False)
    add_intake_note(conversation, text)
    db.commit()
    reply = DRAFTING_REPLY if media is None else "Thanks! I already have your details. " + DRAFTING_REPLY
    return EngineTurnResult(reply=format_sms_auto(reply), llm_called=False)

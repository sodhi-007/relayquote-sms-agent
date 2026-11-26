"""Station 3: Deterministic State-Machine Orchestrator & Broker Handoff Tool."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.db import Conversation, Handoff, Message, utcnow
from app.llm_client import LLMClient
from app.rules import (
    FIELD_PROMPTS,
    check_appetite,
    compute_missing_fields,
    detect_handoff_intent,
    format_sms,
    get_logger,
    validate_field,
)
from app.schemas import MockBMSQuoteRequest, MockBMSQuoteResponse, ValidatedQuotePayload

logger = get_logger("relayquote.engine")

BMSSubmitter = Callable[[str, MockBMSQuoteRequest], MockBMSQuoteResponse]

_HANDOFF_REPLIES: dict[str, str] = {
    "RIBO_ADVICE_REQUEST": (
        "I can't give coverage advice, but a licensed Ontario broker will review your question "
        "and follow up shortly. Reply STOP to opt out."
    ),
    "CUSTOMER_REQUESTED_HUMAN": (
        "No problem! I've routed your request to a licensed Ontario broker who will follow up "
        "with you shortly. Reply STOP to opt out."
    ),
    "CUSTOMER_FRUSTRATED": (
        "Sorry for the frustration. I've escalated your file to a licensed Ontario broker "
        "who will reach out directly. Reply STOP to opt out."
    ),
    "APPETITE_G1_LICENCE": (
        "G1 licence quotes need review by a licensed Ontario broker. I've forwarded your details "
        "and a broker will follow up shortly."
    ),
    "APPETITE_HIGH_CLAIMS": (
        "Quotes with 3+ at-fault claims are handled directly by a licensed Ontario broker. "
        "I've forwarded your details and they will follow up shortly."
    ),
    "APPETITE_CLASSIC_VEHICLE": (
        "Pre-1995 classic vehicles need specialty underwriting. I've routed your details "
        "to a licensed Ontario broker who will follow up shortly."
    ),
}


@dataclass
class EngineTurnResult:
    reply: str
    llm_called: bool
    handed_off: bool = False
    handoff_reason: Optional[str] = None
    bms_quote_id: Optional[str] = None


def build_missing_fields_prompt(missing_fields: list[str], ack_prefix: str = "") -> str:
    """Build a concise plain-text SMS asking for at most 1-2 missing fields (<= 160 chars)."""
    ask = missing_fields[:2]
    if not ask:
        return format_sms("Thanks! Submitting your Ontario auto pre-quote now.")
    if len(ask) == 1:
        question = f"Could you share {FIELD_PROMPTS[ask[0]]}?"
    else:
        question = f"Could you share {FIELD_PROMPTS[ask[0]]} and {FIELD_PROMPTS[ask[1]]}?"
    combined = f"{ack_prefix} {question}".strip() if ack_prefix else question
    return format_sms(combined, max_len=160)


def handoff_to_licensed_broker(
    db: Session,
    conversation: Conversation,
    reason: str,
    summary: str,
) -> tuple[Handoff, str]:
    """FR-5.2: First-class broker handoff tool transitioning state to HANDED_OFF."""
    conversation.workflow_step = "HANDED_OFF"
    conversation.updated_at = utcnow()

    collected_snapshot = conversation.collected_fields or {}
    full_summary = (
        f"Reason: {reason} | Phone: {conversation.phone_masked} | "
        f"Details: {summary} | Collected: {collected_snapshot}"
    )

    handoff = Handoff(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        reason=reason,
        summary=full_summary,
    )
    db.add(handoff)
    db.commit()

    reply_template = _HANDOFF_REPLIES.get(
        reason,
        "A licensed Ontario broker will review your details and follow up with you shortly. Reply STOP to opt out.",
    )
    return handoff, format_sms(reply_template, max_len=160)


def _latest_handoff_reason(db: Session, conversation_id: Any) -> Optional[str]:
    row = db.scalar(
        select(Handoff)
        .where(Handoff.conversation_id == conversation_id)
        .order_by(Handoff.created_at.desc())
        .limit(1)
    )
    return row.reason if row else None


def _recent_history(db: Session, conversation_id: Any, limit: int = 6) -> list[dict[str, str]]:
    rows = db.scalars(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
    ).all()
    return [{"direction": m.direction, "body": m.body} for m in reversed(rows)]


def process_conversation_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    bms_submitter: BMSSubmitter,
    llm_client: Optional[LLMClient] = None,
) -> EngineTurnResult:
    """Execute one deterministic state-machine turn for an OPTED_IN conversation."""
    # FR-5.3: While HANDED_OFF, log and acknowledge without resuming automated quoting.
    if conversation.workflow_step == "HANDED_OFF":
        reason = _latest_handoff_reason(db, conversation.id)
        return EngineTurnResult(
            reply=format_sms(
                "Your file is already with a licensed Ontario broker who will follow up shortly. Reply STOP to opt out."
            ),
            llm_called=False,
            handed_off=True,
            handoff_reason=reason,
            bms_quote_id=conversation.bms_quote_id,
        )

    # Already QUOTED: escalate if asking advice/human, otherwise confirm existing reference ID.
    if conversation.workflow_step == "QUOTED":
        det_handoff = detect_handoff_intent(inbound_text)
        if det_handoff is not None:
            reason, summary = det_handoff
            _, reply = handoff_to_licensed_broker(db, conversation, reason, summary)
            return EngineTurnResult(
                reply=reply,
                llm_called=False,
                handed_off=True,
                handoff_reason=reason,
                bms_quote_id=conversation.bms_quote_id,
            )
        ref = conversation.bms_quote_id or "PENDING"
        return EngineTurnResult(
            reply=format_sms(
                f"Your pre-quote ({ref}) is already submitted! A licensed Ontario broker will follow up. Reply STOP to opt out."
            ),
            llm_called=False,
            handed_off=False,
            bms_quote_id=conversation.bms_quote_id,
        )

    # Active COLLECTING state:
    # 1. Pure-Python RIBO/OTL advice & human escalation guard (defense in depth)
    det_handoff = detect_handoff_intent(inbound_text)
    if det_handoff is not None:
        reason, summary = det_handoff
        _, reply = handoff_to_licensed_broker(db, conversation, reason, summary)
        return EngineTurnResult(
            reply=reply,
            llm_called=False,
            handed_off=True,
            handoff_reason=reason,
        )

    # 2. Compute missing fields deterministically & call LLM strictly for extraction + intent
    current_fields: dict[str, Any] = dict(conversation.collected_fields or {})
    missing_before = compute_missing_fields(current_fields)
    history = _recent_history(db, conversation.id)

    client = llm_client or LLMClient()
    extraction = client.extract(
        user_text=inbound_text,
        collected_fields=current_fields,
        missing_fields=missing_before,
        recent_history=history,
    )

    # 3. Check LLM-detected advice/escalation flags
    if extraction.advice_requested:
        _, reply = handoff_to_licensed_broker(
            db,
            conversation,
            "RIBO_ADVICE_REQUEST",
            "LLM detected request for personalized coverage advice or policy interpretation.",
        )
        return EngineTurnResult(
            reply=reply,
            llm_called=True,
            handed_off=True,
            handoff_reason="RIBO_ADVICE_REQUEST",
        )
    if extraction.human_requested:
        _, reply = handoff_to_licensed_broker(
            db,
            conversation,
            "CUSTOMER_REQUESTED_HUMAN",
            "Customer requested to speak with a licensed human broker.",
        )
        return EngineTurnResult(
            reply=reply,
            llm_called=True,
            handed_off=True,
            handoff_reason="CUSTOMER_REQUESTED_HUMAN",
        )
    if extraction.frustrated:
        _, reply = handoff_to_licensed_broker(
            db,
            conversation,
            "CUSTOMER_FRUSTRATED",
            "Customer expressed frustration; escalated to a licensed broker.",
        )
        return EngineTurnResult(
            reply=reply,
            llm_called=True,
            handed_off=True,
            handoff_reason="CUSTOMER_FRUSTRATED",
        )

    # 4. Pure-Python field validation before merging into collected_fields (FR-4.1)
    candidate_dict = extraction.extracted_fields.model_dump(exclude_none=True)
    validation_errors: list[tuple[str, str]] = []
    newly_saved = 0

    for field_name, raw_value in candidate_dict.items():
        ok, normalized_value, err_msg = validate_field(field_name, raw_value)
        if ok:
            if current_fields.get(field_name) != normalized_value:
                newly_saved += 1
            current_fields[field_name] = normalized_value
        elif err_msg:
            validation_errors.append((field_name, err_msg))

    if newly_saved > 0:
        conversation.collected_fields = current_fields
        flag_modified(conversation, "collected_fields")
        conversation.updated_at = utcnow()
        db.commit()

    # 5. Pure-Python hard-coded appetite triggers (FR-4.2)
    appetite_trigger = check_appetite(current_fields)
    if appetite_trigger is not None:
        reason, summary = appetite_trigger
        _, reply = handoff_to_licensed_broker(db, conversation, reason, summary)
        return EngineTurnResult(
            reply=reply,
            llm_called=True,
            handed_off=True,
            handoff_reason=reason,
        )

    # 6. Return concise clarification prompt if any extracted value failed validation
    if validation_errors:
        _, first_error = validation_errors[0]
        return EngineTurnResult(
            reply=format_sms(first_error, max_len=160),
            llm_called=True,
            handed_off=False,
        )

    # 7. Check if all 6 required fields are collected & valid
    missing_after = compute_missing_fields(current_fields)
    if not missing_after:
        # Commit current conversation state before calling internal /mock-bms/quotes
        conversation.updated_at = utcnow()
        db.commit()

        idempotency_key = f"quote-{conversation.id}-v1"
        validated = ValidatedQuotePayload(**current_fields)
        bms_request = MockBMSQuoteRequest(
            conversation_id=str(conversation.id),
            tenant_id=conversation.tenant_id,
            fields=validated,
        )
        bms_response = bms_submitter(idempotency_key, bms_request)

        conversation.bms_quote_id = bms_response.bms_quote_id
        conversation.workflow_step = "QUOTED"
        conversation.updated_at = utcnow()
        db.commit()

        return EngineTurnResult(
            reply=format_sms(
                f"Thanks! Your Ontario auto pre-quote is submitted (Ref: {bms_response.bms_quote_id}). "
                "A licensed broker will follow up. Reply STOP to opt out.",
                max_len=160,
            ),
            llm_called=True,
            handed_off=False,
            bms_quote_id=bms_response.bms_quote_id,
        )

    # 8. Still missing fields -> ask for 1-2 missing fields (<= 160 chars plain text)
    if newly_saved > 0:
        ack = "Got it, thanks!"
    elif len(current_fields) == 0:
        ack = "Hi! I can start your Ontario auto pre-quote."
    else:
        ack = "Thanks!"

    # If a live LLM provided a safe, concise suggested_reply, still normalize via format_sms;
    # otherwise use our deterministic 1-2 field prompt.
    reply_text = build_missing_fields_prompt(missing_after, ack_prefix=ack)
    return EngineTurnResult(
        reply=reply_text,
        llm_called=True,
        handed_off=False,
    )

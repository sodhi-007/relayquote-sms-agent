"""Station 1: Ingest & Compliance Gate (Twilio signature, MessageSid dedup, CASL STOP/START)."""

from __future__ import annotations

import time
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from twilio.request_validator import RequestValidator

from app.config import Settings, get_settings
from app.db import Conversation, Handoff, Message, utcnow
from app.engine import BMSSubmitter, build_missing_fields_prompt, process_conversation_turn
from app.llm_client import LLMClient
from app.rules import (
    compute_missing_fields,
    format_sms,
    get_logger,
    hash_phone,
    mask_phone,
)
from app.schemas import SimulateResponse

logger = get_logger("relayquote.ingest")

CASL_OPT_OUT_KEYWORDS: frozenset[str] = frozenset(
    {"STOP", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
)
CASL_OPT_IN_KEYWORDS: frozenset[str] = frozenset({"START"})

CASL_OPT_OUT_CONFIRMATION = (
    "You've been unsubscribed and won't receive further texts. Reply START anytime to opt back in."
)


def verify_twilio_signature(
    url: str,
    params: dict[str, str],
    signature: str,
    auth_token: str,
) -> bool:
    """Verify X-Twilio-Signature using Twilio's cryptographic RequestValidator."""
    if not signature or not auth_token:
        return False
    validator = RequestValidator(auth_token)
    return bool(validator.validate(url, params, signature))


def _latest_handoff_reason(db: Session, conversation_id: uuid.UUID) -> Optional[str]:
    row = db.scalar(
        select(Handoff)
        .where(Handoff.conversation_id == conversation_id)
        .order_by(Handoff.created_at.desc())
        .limit(1)
    )
    return row.reason if row else None


def _get_or_create_conversation(
    db: Session,
    tenant_id: str,
    phone_hash: str,
    phone_masked: str,
) -> Conversation:
    conv = db.scalar(
        select(Conversation).where(
            Conversation.tenant_id == tenant_id,
            Conversation.phone_hash == phone_hash,
        )
    )
    if conv is not None:
        return conv

    conv = Conversation(
        tenant_id=tenant_id,
        phone_hash=phone_hash,
        phone_masked=phone_masked,
        consent_status="OPTED_IN",
        workflow_step="COLLECTING",
        collected_fields={},
    )
    db.add(conv)
    try:
        db.commit()
        db.refresh(conv)
        return conv
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id,
                Conversation.phone_hash == phone_hash,
            )
        )
        assert existing is not None
        return existing


def _build_response(
    db: Session,
    conversation: Conversation,
    *,
    reply: str,
    deduplicated: bool,
    llm_called: bool,
    handoff_reason: Optional[str] = None,
) -> SimulateResponse:
    collected = dict(conversation.collected_fields or {})
    missing = compute_missing_fields(collected)
    handed_off = conversation.workflow_step == "HANDED_OFF"
    if handed_off and handoff_reason is None:
        handoff_reason = _latest_handoff_reason(db, conversation.id)
    return SimulateResponse(
        conversation_id=str(conversation.id),
        tenant_id=conversation.tenant_id,
        reply=reply,
        workflow_step=conversation.workflow_step,
        consent_status=conversation.consent_status,
        collected_fields=collected,
        missing_fields=missing,
        handed_off=handed_off,
        handoff_reason=handoff_reason,
        bms_quote_id=conversation.bms_quote_id,
        deduplicated=deduplicated,
        llm_called=llm_called,
    )


def process_inbound_sms(
    db: Session,
    *,
    phone: str,
    body: str,
    message_sid: str,
    bms_submitter: BMSSubmitter,
    tenant_id: Optional[str] = None,
    settings: Optional[Settings] = None,
    llm_client: Optional[LLMClient] = None,
) -> SimulateResponse:
    """Unified inbound SMS pipeline shared by POST /webhooks/twilio and POST /dev/simulate."""
    started = time.perf_counter()
    cfg = settings or get_settings()
    resolved_tenant = (tenant_id or cfg.default_tenant_id).strip() or cfg.default_tenant_id
    sid = message_sid.strip()

    # FR-1.3: Deterministic MessageSid deduplication BEFORE any state mutation
    existing_msg = db.scalar(select(Message).where(Message.message_sid == sid))
    if existing_msg is not None:
        conv = db.get(Conversation, existing_msg.conversation_id)
        assert conv is not None
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info(
            "Duplicate MessageSid dropped with zero state mutation",
            extra={
                "conversation_id": str(conv.id),
                "tenant_id": conv.tenant_id,
                "workflow_step": conv.workflow_step,
                "consent_status": conv.consent_status,
                "latency_ms": latency_ms,
                "llm_called": False,
                "event": "duplicate_message_sid",
            },
        )
        return _build_response(
            db,
            conv,
            reply="",
            deduplicated=True,
            llm_called=False,
        )

    p_hash = hash_phone(phone, cfg.phone_hash_salt)
    p_masked = mask_phone(phone)
    conversation = _get_or_create_conversation(db, resolved_tenant, p_hash, p_masked)

    # Persist inbound message guarded by UNIQUE(message_sid)
    inbound_msg = Message(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        message_sid=sid,
        direction="INBOUND",
        body=body,
        llm_called=False,
    )
    db.add(inbound_msg)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        db.refresh(conversation)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info(
            "Concurrent duplicate MessageSid dropped",
            extra={
                "conversation_id": str(conversation.id),
                "tenant_id": conversation.tenant_id,
                "workflow_step": conversation.workflow_step,
                "consent_status": conversation.consent_status,
                "latency_ms": latency_ms,
                "llm_called": False,
                "event": "duplicate_message_sid_race",
            },
        )
        return _build_response(
            db,
            conversation,
            reply="",
            deduplicated=True,
            llm_called=False,
        )

    # FR-2.1 / FR-2.2: Deterministic CASL STOP / START gate BEFORE any LLM invocation
    normalized_cmd = body.strip().upper()

    if normalized_cmd in CASL_OPT_OUT_KEYWORDS:
        conversation.consent_status = "OPTED_OUT"
        conversation.consent_updated_at = utcnow()
        conversation.updated_at = utcnow()
        reply = format_sms(CASL_OPT_OUT_CONFIRMATION, max_len=160)
        db.add(
            Message(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                message_sid=f"OUT-{uuid.uuid4().hex}",
                direction="OUTBOUND",
                body=reply,
                llm_called=False,
            )
        )
        db.commit()
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info(
            "CASL opt-out processed deterministically",
            extra={
                "conversation_id": str(conversation.id),
                "tenant_id": conversation.tenant_id,
                "workflow_step": conversation.workflow_step,
                "consent_status": conversation.consent_status,
                "latency_ms": latency_ms,
                "llm_called": False,
                "event": "casl_opt_out",
            },
        )
        return _build_response(
            db,
            conversation,
            reply=reply,
            deduplicated=False,
            llm_called=False,
        )

    if conversation.consent_status == "OPTED_OUT":
        if normalized_cmd in CASL_OPT_IN_KEYWORDS:
            conversation.consent_status = "OPTED_IN"
            conversation.consent_updated_at = utcnow()
            conversation.updated_at = utcnow()
            if conversation.workflow_step == "QUOTED":
                reply = format_sms(
                    f"Welcome back! Your pre-quote ({conversation.bms_quote_id}) is on file and a licensed broker will follow up."
                )
            elif conversation.workflow_step == "HANDED_OFF":
                reply = format_sms(
                    "Welcome back! Your file is with a licensed Ontario broker who will follow up shortly."
                )
            else:
                missing = compute_missing_fields(conversation.collected_fields or {})
                reply = build_missing_fields_prompt(missing, ack_prefix="Welcome back! You're opted in.")
            db.add(
                Message(
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    message_sid=f"OUT-{uuid.uuid4().hex}",
                    direction="OUTBOUND",
                    body=reply,
                    llm_called=False,
                )
            )
            db.commit()
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.info(
                "CASL opt-in processed deterministically",
                extra={
                    "conversation_id": str(conversation.id),
                    "tenant_id": conversation.tenant_id,
                    "workflow_step": conversation.workflow_step,
                    "consent_status": conversation.consent_status,
                    "latency_ms": latency_ms,
                    "llm_called": False,
                    "event": "casl_opt_in",
                },
            )
            return _build_response(
                db,
                conversation,
                reply=reply,
                deduplicated=False,
                llm_called=False,
            )

        # Opted-out customer sent non-START message: 0 LLM calls, no quoting follow-up
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info(
            "Suppressed message from OPTED_OUT customer with zero LLM calls",
            extra={
                "conversation_id": str(conversation.id),
                "tenant_id": conversation.tenant_id,
                "workflow_step": conversation.workflow_step,
                "consent_status": conversation.consent_status,
                "latency_ms": latency_ms,
                "llm_called": False,
                "event": "casl_suppressed_opted_out",
            },
        )
        return _build_response(
            db,
            conversation,
            reply="",
            deduplicated=False,
            llm_called=False,
        )

    # Station 3 -> 4 -> 5: Run state-machine orchestrator
    turn_result = process_conversation_turn(
        db=db,
        conversation=conversation,
        inbound_text=body,
        bms_submitter=bms_submitter,
        llm_client=llm_client,
    )

    # Update llm_called audit flag on inbound message & persist sanitized outbound reply
    inbound_msg.llm_called = turn_result.llm_called
    safe_reply = format_sms(turn_result.reply, max_len=160) if turn_result.reply else ""
    if safe_reply:
        db.add(
            Message(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                message_sid=f"OUT-{uuid.uuid4().hex}",
                direction="OUTBOUND",
                body=safe_reply,
                llm_called=turn_result.llm_called,
            )
        )
    db.commit()
    db.refresh(conversation)

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    logger.info(
        "Processed inbound SMS turn",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": conversation.workflow_step,
            "consent_status": conversation.consent_status,
            "latency_ms": latency_ms,
            "llm_called": turn_result.llm_called,
            "handoff_reason": turn_result.handoff_reason,
            "event": "turn_processed",
        },
    )

    return _build_response(
        db,
        conversation,
        reply=safe_reply,
        deduplicated=False,
        llm_called=turn_result.llm_called,
        handoff_reason=turn_result.handoff_reason,
    )

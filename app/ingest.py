"""Station 1: Ingest & Compliance Gate (Twilio signature, MessageSid dedup, CASL STOP/START, Proactive SMS)."""

from __future__ import annotations

import hashlib
import time
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioRestClient

from app.config import Settings, get_settings
from app.db import Conversation, Handoff, Message, ensure_utc, utcnow
from app.followups import note_client_turn, unarchive
from app.engine import (
    build_intake_url,
    build_opt_in_resume_reply,
    build_quote_url,
    process_conversation_turn,
)
from app.llm_client import LLMClient
from app.rules import (
    can_send,
    decrypt_phone,
    encrypt_twilio_address,
    format_sms,
    format_sms_auto,
    get_logger,
    hash_phone,
    mask_phone,
)
from app.schemas import ChatHistoryItem, ChatHistoryResponse, InboundMedia, ReplyButton, SimulateResponse
from app.whatsapp_cloud import META_ROUTE_PREFIX, send_whatsapp_text

logger = get_logger("angad_ai.ingest")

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


def send_proactive_sms(
    db: Session,
    conversation: Conversation,
    body: str,
    *,
    settings: Optional[Settings] = None,
) -> bool:
    """Push the next prompt after web form submission on the user's latest verified channel.

    Meta WhatsApp Cloud API routes are used when the last inbound message came through
    /webhooks/whatsapp; otherwise the signed Twilio route is used. Never logs raw phone numbers.
    """
    cfg = settings or get_settings()
    if not can_send(conversation):
        return False  # kill switch: opted out, rejected or archived

    to_address = decrypt_phone(conversation.phone_encrypted, cfg)
    if not to_address:
        return False

    safe_body = format_sms_auto(body)
    failure_extra = {
        "conversation_id": str(conversation.id),
        "tenant_id": conversation.tenant_id,
        "workflow_step": conversation.workflow_step,
        "llm_called": False,
        "event": "proactive_sms_failed",
    }

    if to_address.startswith(META_ROUTE_PREFIX):
        msg_sid = send_whatsapp_text(to_address[len(META_ROUTE_PREFIX) :], safe_body, settings=cfg)
        if not msg_sid:
            logger.warning(
                "Proactive WhatsApp Cloud message failed; falling back to DONE instruction",
                extra=failure_extra,
            )
            return False
    else:
        if not cfg.proactive_sms_enabled:
            return False
        from_number = decrypt_phone(conversation.twilio_from_encrypted, cfg)
        if not from_number:
            return False
        try:
            twilio_client = TwilioRestClient(cfg.twilio_account_sid, cfg.twilio_auth_token)
            sent = twilio_client.messages.create(to=to_address, from_=from_number, body=safe_body)
            msg_sid = getattr(sent, "sid", None) or f"OUT-{uuid.uuid4().hex}"
        except Exception:
            logger.warning(
                "Proactive Twilio REST SMS failed; falling back to DONE instruction",
                extra=failure_extra,
            )
            return False

    db.add(
        Message(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            message_sid=str(msg_sid),
            direction="OUTBOUND",
            body=safe_body,
            llm_called=True,
        )
    )
    merged = dict(conversation.collected_fields or {})
    merged["pending_sms_delivered"] = True
    conversation.collected_fields = merged
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(conversation, "collected_fields")
    conversation.updated_at = utcnow()
    db.commit()

    logger.info(
        "Dispatched proactive outbound Twilio REST SMS",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": conversation.workflow_step,
            "llm_called": False,
            "event": "proactive_sms_sent",
        },
    )
    return True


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
        workflow_step="INITIAL_CONTACT",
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
    settings: Optional[Settings] = None,
    buttons: Optional[list[tuple[str, str]]] = None,
) -> SimulateResponse:
    cfg = settings or get_settings()
    collected = dict(conversation.collected_fields or {})
    handed_off = conversation.workflow_step == "HANDED_OFF"
    if handed_off and handoff_reason is None:
        handoff_reason = _latest_handoff_reason(db, conversation.id)

    form_url = build_intake_url(conversation.form_token, cfg) if conversation.form_token else None
    quote_url = build_quote_url(conversation.quote_token, cfg) if conversation.quote_token else None

    return SimulateResponse(
        conversation_id=str(conversation.id),
        tenant_id=conversation.tenant_id,
        reply=reply,
        reply_buttons=[ReplyButton(id=bid, title=title) for bid, title in buttons or []],
        workflow_step=conversation.workflow_step,
        consent_status=conversation.consent_status,
        client_type=conversation.client_type,
        form_token=conversation.form_token,
        form_url=form_url,
        quote_token=conversation.quote_token,
        quote_url=quote_url,
        quote_ref=collected.get("quote_ref"),
        collected_fields=collected,
        handed_off=handed_off,
        handoff_reason=handoff_reason,
        deduplicated=deduplicated,
        llm_called=llm_called,
    )


MAX_CHAT_HISTORY_ITEMS = 200


def simulated_chat_history(
    db: Session, phone: str, *, tenant_id: Optional[str] = None, settings: Optional[Settings] = None
) -> ChatHistoryResponse:
    """The web chat's past messages, plus each proposal at the moment it was sent.

    Only simulated (web chat) conversations can be read: the phone is hashed with the simulator
    salt, so a real WhatsApp or SMS number never matches.
    """
    from app.db import IntakeDocument, Proposal
    from app.engine import ACK_MESSAGE, missing_fields_message
    from app.proposal_service import proposal_summary

    cfg = settings or get_settings()
    resolved_tenant = (tenant_id or cfg.default_tenant_id).strip() or cfg.default_tenant_id
    p_hash = hash_phone(phone, f"simulator:{cfg.phone_hash_salt}")
    conv = db.scalar(
        select(Conversation).where(Conversation.tenant_id == resolved_tenant, Conversation.phone_hash == p_hash)
    )
    if conv is None:
        return ChatHistoryResponse(workflow_step="INITIAL_CONTACT", consent_status="OPTED_IN")

    items = [
        ChatHistoryItem(
            role="user" if m.direction == "INBOUND" else "agent", text=m.body, at=ensure_utc(m.created_at)
        )
        for m in db.scalars(select(Message).where(Message.conversation_id == conv.id))
    ]
    sent = db.scalars(
        select(Proposal).where(Proposal.conversation_id == conv.id, Proposal.sent_at.is_not(None))
    )
    items += [
        ChatHistoryItem(role="proposal", text=proposal_summary(p, cfg), at=ensure_utc(p.sent_at)) for p in sent
    ]
    # A web form submitted in another tab is answered on the client's channel, and a web chat has
    # none, so rebuild that reply here: the list of missing fields, or the confirmation.
    forms = db.scalars(
        select(IntakeDocument).where(IntakeDocument.conversation_id == conv.id, IntakeDocument.source == "form")
    )
    items += [
        ChatHistoryItem(
            role="agent",
            text=missing_fields_message(conv, doc.missing_fields, cfg) if doc.missing_fields else ACK_MESSAGE,
            at=ensure_utc(doc.received_at),
        )
        for doc in forms
    ]
    items.sort(key=lambda item: item.at)
    return ChatHistoryResponse(
        workflow_step=conv.workflow_step,
        consent_status=conv.consent_status,
        items=items[-MAX_CHAT_HISTORY_ITEMS:],
        pending_prompt=(conv.collected_fields or {}).get("pending_sms_prompt") or None,
    )


def process_inbound_sms(
    db: Session,
    *,
    phone: str,
    body: str,
    message_sid: str,
    tenant_id: Optional[str] = None,
    settings: Optional[Settings] = None,
    llm_client: Optional[LLMClient] = None,
    verified_twilio_to: Optional[str] = None,
    meta_recipient: Optional[str] = None,
    media: Optional[InboundMedia] = None,
    simulated: bool = False,
) -> SimulateResponse:
    """Unified inbound pipeline shared by /webhooks/twilio, /webhooks/whatsapp and /dev/simulate.

    `meta_recipient` is the signature-verified WhatsApp Cloud API reply address (phone or BSUID).
    `media` is a file or photo the user sent; `body` is then its caption (possibly empty).
    """
    started = time.perf_counter()
    cfg = settings or get_settings()
    resolved_tenant = (tenant_id or cfg.default_tenant_id).strip() or cfg.default_tenant_id
    sid = message_sid.strip()
    salt = f"simulator:{cfg.phone_hash_salt}" if simulated else cfg.phone_hash_salt
    p_hash = hash_phone(phone, salt)
    if simulated:
        # Caller-supplied simulator IDs must never match a real Twilio message or another chat.
        identity = f"{resolved_tenant}:{p_hash}:{sid}".encode("utf-8")
        sid = f"SIM-{hashlib.sha256(identity).hexdigest()}"

    # Deterministic MessageSid deduplication BEFORE any state mutation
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
            settings=cfg,
        )

    p_masked = mask_phone(phone)
    conversation = _get_or_create_conversation(db, resolved_tenant, p_hash, p_masked)

    inbound_msg = Message(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        message_sid=sid,
        direction="INBOUND",
        body=body if media is None else f"[{media.kind}: {media.filename or media.mime_type}] {body}".strip(),
        llm_called=False,
    )
    db.add(inbound_msg)
    # The client just wrote: restart the follow-up clock, and reopen an archived conversation.
    note_client_turn(conversation)
    unarchive(conversation)
    if simulated and (conversation.collected_fields or {}).get("channel") != "web":
        conversation.collected_fields = {**(conversation.collected_fields or {}), "channel": "web"}
    if not simulated:
        # Commit the signed return route with the inbound SID. Retries cannot overwrite it.
        sender = (verified_twilio_to or "").strip()
        meta_route = (meta_recipient or "").strip()
        if meta_route:
            conversation.phone_encrypted = encrypt_twilio_address(f"{META_ROUTE_PREFIX}{meta_route}", cfg)
            conversation.twilio_from_encrypted = None
        elif sender and sender.startswith("whatsapp:") == phone.startswith("whatsapp:"):
            conversation.phone_encrypted = encrypt_twilio_address(phone, cfg)
            conversation.twilio_from_encrypted = encrypt_twilio_address(sender, cfg)
        else:
            # Unverifiable inbound: drop any stored route so follow-ups can't be redirected.
            conversation.phone_encrypted = None
            conversation.twilio_from_encrypted = None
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
            settings=cfg,
        )

    # Deterministic CASL STOP / START gate BEFORE any LLM invocation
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
            settings=cfg,
        )

    if conversation.consent_status == "OPTED_OUT":
        if normalized_cmd in CASL_OPT_IN_KEYWORDS:
            conversation.consent_status = "OPTED_IN"
            conversation.consent_updated_at = utcnow()
            conversation.updated_at = utcnow()
            reply = build_opt_in_resume_reply(conversation, cfg)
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
                settings=cfg,
            )

        # Opted-out customer sent non-START message: 0 LLM calls, silent response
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
            settings=cfg,
        )

    # State-machine turn execution
    turn_result = process_conversation_turn(
        db=db,
        conversation=conversation,
        inbound_text=body,
        media=media,
        settings=cfg,
        llm_client=llm_client,
        message_sid=sid,
    )

    inbound_msg.llm_called = turn_result.llm_called
    safe_reply = format_sms_auto(turn_result.reply) if turn_result.reply else ""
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
            "client_type": conversation.client_type,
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
        settings=cfg,
        buttons=turn_result.buttons if safe_reply else None,
    )

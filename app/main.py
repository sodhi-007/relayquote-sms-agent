"""FastAPI entrypoint for Angad AI Services SMS intake, web requirements forms, and quoting."""

from __future__ import annotations

import hmac
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from twilio.twiml.messaging_response import MessagingResponse

from app.config import get_settings
from app.db import Conversation, ensure_utc, get_db, init_db, utcnow
from app.engine import ACTIVE_FOLLOWUP_STEPS, build_followup_nudge
from app.ingest import process_inbound_sms, simulated_chat_history, verify_twilio_signature
from app.llm_client import close_http_client
from app.rules import get_logger
from app.schemas import (
    ChatHistoryRequest,
    ChatHistoryResponse,
    FollowupItem,
    FollowupRequest,
    FollowupResponse,
    SimulateRequest,
    SimulateResponse,
)
from app.web_forms import router as web_forms_router
from app.worker import start_worker, stop_worker
from app.whatsapp_cloud import (
    parse_inbound_messages,
    send_whatsapp_buttons,
    send_whatsapp_text,
    verify_meta_signature,
    verify_subscription,
)

logger = get_logger("angad_ai.api")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    settings = get_settings()
    if settings.worker_enabled:
        start_worker(settings.worker_poll_seconds)
    try:
        yield
    finally:
        stop_worker()
        close_http_client()


def _require_api_key(request: Request, expected: str) -> None:
    """Reject the request unless X-Api-Key matches. An empty expected key always rejects."""
    supplied = request.headers.get("X-Api-Key", "")
    if not expected or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Api-Key")


app = FastAPI(
    title="Angad AI Services — SMS Intake & Quoting Engine",
    version="0.2.0",
    description=(
        "WhatsApp (Meta Cloud API), Twilio and web chat client intake, RAG use-case discovery, "
        "web forms, and deterministic quoting."
    ),
    lifespan=lifespan,
)
app.include_router(web_forms_router)


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, str]:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database connection failed.") from exc
    return {"status": "ok", "db": "connected"}


def _resolve_twilio_webhook_url(request: Request, public_base_url: str) -> str:
    base = (public_base_url or "").strip().rstrip("/")
    if base:
        url = f"{base}/webhooks/twilio"
        if request.url.query:
            return f"{url}?{request.url.query}"
        return url
    return str(request.url)


async def _read_twilio_form(request: Request) -> dict[str, str]:
    """Read all POSTed Twilio form fields so cryptographic signature validation covers every parameter."""
    form = await request.form()
    return {key: str(value) for key, value in form.items()}


@app.post("/webhooks/twilio")
def twilio_webhook(
    request: Request,
    form_params: dict[str, str] = Depends(_read_twilio_form),
    db: Session = Depends(get_db),
) -> Response:
    """Production-shaped Twilio SMS/WhatsApp webhook returning TwiML XML."""
    settings = get_settings()

    message_sid = form_params.get("MessageSid", "").strip()
    sender = form_params.get("From", "").strip()
    body = form_params.get("Body", "")
    tenant_id = form_params.get("TenantId")

    if not message_sid or not sender:
        raise HTTPException(
            status_code=422, detail="Missing required Twilio fields: MessageSid and From."
        )

    if settings.verify_twilio_signature:
        signature = request.headers.get("X-Twilio-Signature", "")
        validation_url = _resolve_twilio_webhook_url(request, settings.public_base_url)
        if not verify_twilio_signature(
            url=validation_url,
            params=form_params,
            signature=signature,
            auth_token=settings.twilio_auth_token,
        ):
            logger.warning(
                "Rejected Twilio webhook due to signature mismatch",
                extra={
                    "workflow_step": "INGEST",
                    "llm_called": False,
                    "event": "twilio_signature_invalid",
                },
            )
            raise HTTPException(status_code=403, detail="Invalid Twilio signature.")

    result = process_inbound_sms(
        db=db,
        phone=sender,
        body=body,
        message_sid=message_sid,
        tenant_id=tenant_id,
        settings=settings,
        verified_twilio_to=form_params.get("To") if settings.verify_twilio_signature else None,
    )

    if result.deduplicated or not result.reply:
        return Response(content="<Response/>", media_type="text/xml")

    twiml = MessagingResponse()
    twiml.message(result.reply)
    return Response(content=str(twiml), media_type="text/xml")


async def _read_raw_body(request: Request) -> bytes:
    """Read the exact POST bytes; Meta signs the raw payload, not the parsed JSON."""
    return await request.body()


@app.get("/webhooks/whatsapp")
def whatsapp_webhook_verify(request: Request) -> Response:
    """Meta webhook verification handshake (App Dashboard > WhatsApp > Configuration)."""
    params = request.query_params
    challenge = verify_subscription(
        params.get("hub.mode"),
        params.get("hub.verify_token"),
        params.get("hub.challenge"),
        get_settings(),
    )
    if challenge is None:
        raise HTTPException(status_code=403, detail="WhatsApp webhook verification failed.")
    return Response(content=challenge, media_type="text/plain")


@app.post("/webhooks/whatsapp")
def whatsapp_webhook(
    request: Request,
    raw_body: bytes = Depends(_read_raw_body),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Meta WhatsApp Cloud API webhook: same intake pipeline, replies sent via the Graph API."""
    settings = get_settings()
    if not settings.whatsapp_cloud_enabled:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API channel is not configured.")

    if not verify_meta_signature(
        raw_body, request.headers.get("X-Hub-Signature-256", ""), settings.whatsapp_app_secret
    ):
        logger.warning(
            "Rejected WhatsApp webhook due to signature mismatch",
            extra={"workflow_step": "INGEST", "llm_called": False, "event": "whatsapp_signature_invalid"},
        )
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256.")

    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Webhook body is not valid JSON.") from exc

    # Status callbacks (sent/delivered/read) carry no `messages` and are acknowledged with 200.
    for inbound in parse_inbound_messages(payload, settings):
        result = process_inbound_sms(
            db=db,
            phone=inbound.identity,
            body=inbound.body,
            message_sid=inbound.message_id,
            settings=settings,
            meta_recipient=inbound.recipient,
            media=inbound.media,
        )
        if result.deduplicated or not result.reply:
            continue
        if result.reply_buttons:
            buttons = [(b.id, b.title) for b in result.reply_buttons]
            if send_whatsapp_buttons(inbound.recipient, result.reply, buttons, settings=settings):
                continue
        send_whatsapp_text(inbound.recipient, result.reply, settings=settings)

    return {"status": "ok"}


@app.post("/dev/simulate", response_model=SimulateResponse)
def dev_simulate(
    payload: SimulateRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> SimulateResponse:
    """Local/remote simulation endpoint executing the identical SMS intake pipeline.

    Open while DEMO_CHAT_ENABLED=true, because the public /chat page calls it. Simulated phones use
    a separate hash salt, so they can never reach a real WhatsApp or SMS conversation.
    """
    settings = get_settings()
    if not settings.demo_chat_enabled:
        _require_api_key(request, settings.dev_api_key)
    message_sid = payload.message_sid or f"SIM-{uuid.uuid4().hex}"
    return process_inbound_sms(
        db=db,
        phone=payload.phone,
        body=payload.body,
        message_sid=message_sid,
        tenant_id=payload.tenant_id,
        simulated=True,
    )


@app.post("/dev/chat-history", response_model=ChatHistoryResponse)
def dev_chat_history(
    payload: ChatHistoryRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> ChatHistoryResponse:
    """Past messages of one web chat, so the /chat page survives a reload and shows the proposal
    as soon as it is sent. POST keeps the chat ID out of access logs. Same access rule as
    /dev/simulate; only simulated conversations can be read.
    """
    settings = get_settings()
    if not settings.demo_chat_enabled:
        _require_api_key(request, settings.dev_api_key)
    return simulated_chat_history(db, payload.phone, tenant_id=payload.tenant_id, settings=settings)


@app.post("/jobs/followups", response_model=FollowupResponse)
def run_followups(
    request: Request,
    payload: Optional[FollowupRequest] = Body(default=None),
    idle_hours: Optional[float] = None,
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
) -> FollowupResponse:
    """Query idle OPTED_IN active conversations and return polite follow-up nudges."""
    settings = get_settings()
    if settings.jobs_api_key:
        _require_api_key(request, settings.jobs_api_key)
    req = payload or FollowupRequest()
    effective_hours = idle_hours if idle_hours is not None else req.idle_hours
    effective_tenant = tenant_id if tenant_id is not None else req.tenant_id

    cutoff = utcnow() - timedelta(hours=effective_hours)
    stmt = select(Conversation).where(
        Conversation.workflow_step.in_(ACTIVE_FOLLOWUP_STEPS),
        Conversation.consent_status == "OPTED_IN",
    )
    if effective_tenant:
        stmt = stmt.where(Conversation.tenant_id == effective_tenant)

    candidates = db.scalars(stmt.order_by(Conversation.updated_at.asc())).all()
    nudges: list[FollowupItem] = []

    for conv in candidates:
        if ensure_utc(conv.updated_at) > cutoff:
            continue
        nudge = build_followup_nudge(conv, settings)
        nudges.append(
            FollowupItem(
                conversation_id=str(conv.id),
                tenant_id=conv.tenant_id,
                phone_masked=conv.phone_masked,
                workflow_step=conv.workflow_step,
                nudge_text=nudge,
            )
        )

    logger.info(
        "Executed scheduled follow-up sweep",
        extra={
            "tenant_id": effective_tenant or "all",
            "workflow_step": "FOLLOWUP_SWEEP",
            "llm_called": False,
            "event": "jobs_followups",
        },
    )
    return FollowupResponse(count=len(nudges), nudges=nudges)

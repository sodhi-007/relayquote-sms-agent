"""FastAPI entrypoint for Angad AI Services SMS intake, web requirements forms, and quoting."""

from __future__ import annotations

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
from app.ingest import process_inbound_sms, verify_twilio_signature
from app.llm_client import close_http_client
from app.rules import get_logger
from app.schemas import (
    FollowupItem,
    FollowupRequest,
    FollowupResponse,
    SimulateRequest,
    SimulateResponse,
)
from app.web_forms import router as web_forms_router

logger = get_logger("angad_ai.api")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    try:
        yield
    finally:
        close_http_client()


app = FastAPI(
    title="Angad AI Services — SMS Intake & Quoting Engine",
    version="0.2.0",
    description="Asynchronous Twilio SMS client intake, RAG use-case discovery, web forms, and deterministic quoting.",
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
    )

    if result.deduplicated or not result.reply:
        return Response(content="<Response/>", media_type="text/xml")

    twiml = MessagingResponse()
    twiml.message(result.reply)
    return Response(content=str(twiml), media_type="text/xml")


@app.post("/dev/simulate", response_model=SimulateResponse)
def dev_simulate(
    payload: SimulateRequest,
    db: Session = Depends(get_db),
) -> SimulateResponse:
    """Local/remote simulation endpoint executing the identical SMS intake pipeline."""
    message_sid = payload.message_sid or f"SIM-{uuid.uuid4().hex}"
    return process_inbound_sms(
        db=db,
        phone=payload.phone,
        body=payload.body,
        message_sid=message_sid,
        tenant_id=payload.tenant_id,
    )


@app.post("/jobs/followups", response_model=FollowupResponse)
def run_followups(
    payload: Optional[FollowupRequest] = Body(default=None),
    idle_hours: Optional[float] = None,
    tenant_id: Optional[str] = None,
    db: Session = Depends(get_db),
) -> FollowupResponse:
    """Query idle OPTED_IN active conversations and return polite follow-up nudges."""
    req = payload or FollowupRequest()
    effective_hours = idle_hours if idle_hours is not None else req.idle_hours
    effective_tenant = tenant_id if tenant_id is not None else req.tenant_id
    settings = get_settings()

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

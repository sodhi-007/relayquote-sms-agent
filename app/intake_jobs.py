"""Background job: download a WhatsApp file, read it, and merge it into the client's intake.

Runs in the worker so the WhatsApp webhook can answer Meta immediately. Engine and ingest are
imported inside the handler because they import this module (to know the job kind).
"""

from __future__ import annotations

import hashlib

from sqlalchemy.orm import Session

from app.db import Conversation, Job
from app.worker import register_handler

READ_INTAKE_FILE_JOB = "read_intake_file"


def _conversation_waiting_for_intake(db: Session, job: Job) -> Conversation | None:
    conversation = db.get(Conversation, job.conversation_id) if job.conversation_id else None
    if conversation is None or conversation.consent_status != "OPTED_IN":
        return None
    if conversation.workflow_step != "AWAITING_INTAKE":
        return None  # already drafting, handed off, or restarted: nothing to do
    return conversation


def _run_read_intake_file(db: Session, job: Job) -> None:
    from app.engine import apply_intake, unsupported_file_message
    from app.ingest import send_proactive_sms
    from app.intake_docs import UnsupportedDocument, read_document
    from app.llm_client import LLMClient
    from app.whatsapp_cloud import MediaUnavailable, download_media

    conversation = _conversation_waiting_for_intake(db, job)
    if conversation is None:
        return

    payload = job.payload or {}
    try:
        data, mime_type = download_media(str(payload.get("media_id", "")))
        text = read_document(data, mime_type or str(payload.get("mime_type", "")), str(payload.get("filename", "")))
    except MediaUnavailable:
        reply = unsupported_file_message(conversation, "unreadable")
        send_proactive_sms(db, conversation, reply)
        return
    except UnsupportedDocument as exc:
        send_proactive_sms(db, conversation, unsupported_file_message(conversation, exc.reason))
        return

    asked = list((conversation.collected_fields or {}).get("intake_missing") or [])
    extracted = LLMClient().extract_intake(text, asked)  # network errors raise: the worker retries
    reply = apply_intake(
        db,
        conversation,
        extracted=extracted,
        source="whatsapp_file",
        request_source="document",
        text=text,
        mime_type=mime_type,
        sha256=hashlib.sha256(data).hexdigest(),
    )
    send_proactive_sms(db, conversation, reply)


def _gave_up_reading_file(db: Session, job: Job) -> None:
    from app.engine import unsupported_file_message
    from app.ingest import send_proactive_sms

    conversation = _conversation_waiting_for_intake(db, job)
    if conversation is not None:
        send_proactive_sms(db, conversation, unsupported_file_message(conversation, "unreadable"))


register_handler(READ_INTAKE_FILE_JOB, _run_read_intake_file, on_give_up=_gave_up_reading_file)

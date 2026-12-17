"""Email notifications to Angad (handoffs now; proposal failovers and acceptances later).

Emails are queued as ``notify_owner`` jobs so a slow or failing SMTP server never delays a client
reply, and failed sends are retried by the worker. Notifications are skipped (and logged) until
SMTP_HOST and OWNER_EMAIL are configured.
"""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from typing import Optional

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import Conversation, Job
from app.rules import get_logger
from app.worker import enqueue_job, register_handler

logger = get_logger("angad_ai.notify")

NOTIFY_OWNER_JOB = "notify_owner"
SUBJECT_PREFIX = "[Angad AI Services] "


def send_owner_email(subject: str, body: str, settings: Optional[Settings] = None) -> None:
    """Send one email to OWNER_EMAIL. Raises on SMTP errors so the job is retried."""
    cfg = settings or get_settings()
    msg = EmailMessage()
    msg["Subject"] = SUBJECT_PREFIX + subject
    msg["From"] = cfg.smtp_from or cfg.smtp_username or cfg.owner_email
    msg["To"] = cfg.owner_email
    msg.set_content(body)

    if cfg.smtp_port == 465:
        server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20)
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20)
    with server:
        if cfg.smtp_port != 465:
            server.starttls()
        if cfg.smtp_username:
            server.login(cfg.smtp_username, cfg.smtp_password)
        server.send_message(msg)


def notify_owner(
    db: Session,
    subject: str,
    body: str,
    conversation: Optional[Conversation] = None,
) -> Optional[Job]:
    """Queue an email to Angad in the caller's transaction. Returns None when email is off."""
    if not get_settings().email_enabled:
        logger.info(
            "Owner email skipped (SMTP not configured)",
            extra={"event": "owner_email_disabled", "detail": subject, "llm_called": False},
        )
        return None
    return enqueue_job(
        db,
        NOTIFY_OWNER_JOB,
        {"subject": subject, "body": body},
        conversation=conversation,
    )


def _run_notify_owner(_db: Session, job: Job) -> None:
    send_owner_email(str(job.payload.get("subject", "")), str(job.payload.get("body", "")))


register_handler(NOTIFY_OWNER_JOB, _run_notify_owner)

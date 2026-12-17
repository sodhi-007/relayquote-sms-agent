"""Follow-ups for clients who go quiet, then a silent archive.

Silence is counted from ``Conversation.waiting_since``: the moment it became the client's turn
(their last message, form or file, or our latest proposal). In a waiting step:

    reminder 1 after FOLLOWUP_FIRST_HOURS (48 h), reminder 2 after FOLLOWUP_SECOND_HOURS (5 days),
    then ARCHIVED after ARCHIVE_AFTER_HOURS (14 days) with no message.

Every send goes through ``can_send()`` (opted in, not rejected or archived). WhatsApp only takes
free text within 24 h of the client's last message, so later reminders use the approved
``WHATSAPP_REMINDER_TEMPLATE``; without one the reminder is skipped (logged) and the schedule
moves on. Any message from the client resets the clock, and a message to an archived
conversation picks it up where it was.

The sweep runs from the worker thread every FOLLOWUP_SWEEP_MINUTES and from POST /jobs/followups.
Each action is claimed with a conditional UPDATE, so two sweeps at once never double-send.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import Conversation, Message, Proposal, ensure_utc, utcnow
from app.rules import can_send, decrypt_phone, format_sms_auto, get_logger

logger = get_logger("angad_ai.followups")

# Steps where we are waiting on the client.
FOLLOWUP_STEPS: tuple[str, ...] = ("AWAITING_INTAKE", "PROPOSAL_SENT", "AWAITING_SCOPE_CONFIRM")
WHATSAPP_WINDOW = timedelta(hours=24)
MIN_GAP_BETWEEN_REMINDERS = timedelta(hours=24)  # shortened when the schedule itself is shorter


@dataclass
class FollowupAction:
    conversation: Conversation
    step: str  # the step when the sweep looked at it
    action: str  # "reminder_1" | "reminder_2" | "archived"
    text: str = ""
    delivered: bool = False
    channel: str = ""  # "whatsapp_text" | "whatsapp_template" | "sms" | "web" | why it was not sent


# ---------------------------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------------------------


def _latest_proposal(db: Session, conv: Conversation) -> Optional[Proposal]:
    return db.scalar(
        select(Proposal)
        .where(Proposal.conversation_id == conv.id, Proposal.status == "SENT")
        .order_by(Proposal.version.desc())
        .limit(1)
    )


def reminder_text(db: Session, conv: Conversation, number: int, settings: Optional[Settings] = None) -> str:
    from app.engine import build_followup_nudge, build_intake_url
    from app.proposal_service import build_proposal_url

    cfg = settings or get_settings()
    last = number >= 2
    step = conv.workflow_step
    proposal = _latest_proposal(db, conv) if step in ("PROPOSAL_SENT", "AWAITING_SCOPE_CONFIRM") else None

    if step == "AWAITING_SCOPE_CONFIRM" and proposal is not None:
        lead = "Last check-in" if last else "Hi"
        return format_sms_auto(
            f"{lead} from Angad AI Services: the Phase 1 scope of {proposal.ref} v{proposal.version} is ready "
            "to lock. Reply CONFIRM to go ahead, Request changes, or Not interested to close it."
        )
    if proposal is not None:
        url = build_proposal_url(proposal, cfg)
        if last:
            return format_sms_auto(
                f"Last check-in on your AI proposal {proposal.ref}: {url} Reply anytime to go ahead or "
                "change it, or Not interested to close it."
            )
        return format_sms_auto(
            f"Hi! Just checking in on your AI proposal {proposal.ref}: {url} Reply Accept, "
            "Request changes or Not interested."
        )
    if last and conv.form_token:
        return format_sms_auto(
            "Last check-in from Angad AI Services: your tailored AI proposal is one short form away: "
            f"{build_intake_url(conv.form_token, cfg)} Reply Not interested to close this."
        )
    return build_followup_nudge(conv, cfg)


# ---------------------------------------------------------------------------------------------
# What is due
# ---------------------------------------------------------------------------------------------


def due_action(conv: Conversation, now: datetime, settings: Optional[Settings] = None) -> Optional[str]:
    """The follow-up due for this conversation now, if any."""
    cfg = settings or get_settings()
    if conv.workflow_step not in FOLLOWUP_STEPS or not can_send(conv):
        return None
    since = ensure_utc(conv.waiting_since or conv.updated_at)
    quiet = now - since
    if quiet >= timedelta(hours=cfg.archive_after_hours):
        return "archived"
    sent = conv.followup_count or 0
    if sent == 0 and quiet >= timedelta(hours=cfg.followup_first_hours):
        return "reminder_1"
    if sent == 1 and quiet >= timedelta(hours=cfg.followup_second_hours):
        last = (conv.collected_fields or {}).get("last_followup_at")
        gap = min(MIN_GAP_BETWEEN_REMINDERS, timedelta(hours=cfg.followup_second_hours - cfg.followup_first_hours))
        if last and now - ensure_utc(datetime.fromisoformat(last)) < gap:
            return None  # e.g. the app was down: never send both reminders back to back
        return "reminder_2"
    return None


def _claim(db: Session, conv: Conversation, step: str, action: str, now: datetime) -> bool:
    """Take this action for this conversation once, even with two sweeps running."""
    values: dict = {"followup_count": (conv.followup_count or 0) + 1, "updated_at": now}
    if action == "archived":
        values = {"workflow_step": "ARCHIVED", "updated_at": now}
    result = db.execute(
        update(Conversation)
        .where(
            Conversation.id == conv.id,
            Conversation.workflow_step == step,
            Conversation.followup_count == (conv.followup_count or 0),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if result.rowcount != 1:
        return False
    db.refresh(conv)
    return True


# ---------------------------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------------------------


def _record_outbound(db: Session, conv: Conversation, body: str, sid: str) -> None:
    db.add(
        Message(
            tenant_id=conv.tenant_id,
            conversation_id=conv.id,
            message_sid=sid,
            direction="OUTBOUND",
            body=body,
            llm_called=False,
        )
    )
    db.commit()


def _last_inbound_at(db: Session, conv: Conversation) -> Optional[datetime]:
    value = db.scalar(
        select(func.max(Message.created_at)).where(
            Message.conversation_id == conv.id, Message.direction == "INBOUND"
        )
    )
    return ensure_utc(value) if value is not None else None


def send_reminder(db: Session, conv: Conversation, text: str, now: datetime, settings: Optional[Settings] = None) -> tuple[bool, str]:
    """Deliver one reminder on the client's channel. Returns (delivered, channel or reason)."""
    from app.ingest import send_proactive_sms
    from app.whatsapp_cloud import META_ROUTE_PREFIX, send_whatsapp_template

    cfg = settings or get_settings()
    if not can_send(conv):
        return False, "blocked"
    route = decrypt_phone(conv.phone_encrypted, cfg)
    if not route:
        if (conv.collected_fields or {}).get("channel") == "web":
            # The web chat has no push channel: the reminder shows up in its history.
            _record_outbound(db, conv, text, f"FU-SIM-{uuid.uuid4().hex}")
            return True, "web"
        return False, "no_route"

    if route.startswith(META_ROUTE_PREFIX):
        last_in = _last_inbound_at(db, conv)
        if last_in is not None and now - last_in < WHATSAPP_WINDOW:
            return (send_proactive_sms(db, conv, text, settings=cfg), "whatsapp_text")
        if not cfg.whatsapp_reminder_template:
            return False, "needs_whatsapp_template"
        sid = send_whatsapp_template(
            route[len(META_ROUTE_PREFIX):],
            cfg.whatsapp_reminder_template,
            [text],
            language=cfg.whatsapp_template_language,
            settings=cfg,
        )
        if not sid:
            return False, "whatsapp_template_failed"
        _record_outbound(db, conv, text, sid)
        return True, "whatsapp_template"

    return (send_proactive_sms(db, conv, text, settings=cfg), "sms")


# ---------------------------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------------------------


def _note(conv: Conversation, **fields: object) -> None:
    from app.engine import _save_state_fields

    _save_state_fields(conv, dict(fields))


def run_followup_sweep(
    db: Session,
    *,
    now: Optional[datetime] = None,
    tenant_id: Optional[str] = None,
    dry_run: bool = False,
    settings: Optional[Settings] = None,
) -> list[FollowupAction]:
    """Send due reminders and archive long-silent conversations. ``dry_run`` only reports."""
    cfg = settings or get_settings()
    moment = now or utcnow()
    stmt = select(Conversation).where(
        Conversation.workflow_step.in_(FOLLOWUP_STEPS),
        Conversation.consent_status == "OPTED_IN",
    )
    if tenant_id:
        stmt = stmt.where(Conversation.tenant_id == tenant_id)

    actions: list[FollowupAction] = []
    for conv in db.scalars(stmt.order_by(Conversation.waiting_since.asc())).all():
        action = due_action(conv, moment, cfg)
        if action is None:
            continue
        step = conv.workflow_step
        item = FollowupAction(conversation=conv, step=step, action=action)
        if action != "archived":
            item.text = reminder_text(db, conv, 1 if action == "reminder_1" else 2, cfg)
        if dry_run:
            actions.append(item)
            continue
        if not _claim(db, conv, step, action, moment):
            continue

        extra = {
            "conversation_id": str(conv.id),
            "tenant_id": conv.tenant_id,
            "workflow_step": conv.workflow_step,
            "llm_called": False,
        }
        if action == "archived":
            _note(conv, archived_from=step)
            db.commit()
            item.channel = "none"
            logger.info("Silent conversation archived", extra={**extra, "event": "conversation_archived", "detail": f"from={step}"})
        else:
            item.delivered, item.channel = send_reminder(db, conv, item.text, moment, cfg)
            _note(conv, last_followup_at=moment.isoformat())
            db.commit()
            logger.info(
                "Follow-up reminder " + ("sent" if item.delivered else "not sent"),
                extra={
                    **extra,
                    "event": "followup_sent" if item.delivered else "followup_not_sent",
                    "detail": f"{action} channel={item.channel}",
                },
            )
        actions.append(item)

    logger.info(
        "Follow-up sweep finished",
        extra={
            "tenant_id": tenant_id or "all",
            "workflow_step": "FOLLOWUP_SWEEP",
            "llm_called": False,
            "event": "followup_sweep",
            "detail": f"actions={len(actions)} dry_run={dry_run}",
        },
    )
    return actions


def scheduled_sweep() -> None:
    """Entry point for the worker thread."""
    from app.db import get_session_factory

    with get_session_factory()() as db:
        run_followup_sweep(db)


def note_client_turn(conv: Conversation, now: Optional[datetime] = None) -> None:
    """It is the client's turn now: restart the silence clock and the reminder count."""
    conv.waiting_since = now or utcnow()
    conv.followup_count = 0


def unarchive(conv: Conversation) -> None:
    """A client who writes to an archived conversation continues where they left off."""
    if conv.workflow_step != "ARCHIVED":
        return
    from app.engine import _save_state_fields

    fields = conv.collected_fields or {}
    conv.workflow_step = fields.get("archived_from") or "AWAITING_INTAKE"
    _save_state_fields(conv, {"archived_from": None})

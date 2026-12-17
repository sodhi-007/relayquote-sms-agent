"""State-Machine Orchestrator for Angad AI Services intake, RAG discovery, and deterministic quoting."""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import Settings, get_settings
from app.db import Conversation, Handoff, Message, Quote, RequirementsSubmission, utcnow
from app.llm_client import LLMClient
from app.pricing_engine import calculate_quote, resolve_volume_bucket
from app.rag_analyzer import (
    analyze_requirements_submission,
    generate_org_clarifications,
    get_use_case_map,
)
from app.rules import (
    classify_client_type_deterministic,
    detect_handoff_intent,
    format_sms,
    format_sms_auto,
    get_logger,
    parse_use_case_selection,
)
from app.notify import notify_owner
from app.schemas import ClientType, SizingParameters, UseCaseRecord

logger = get_logger("angad_ai.engine")

ACTIVE_FOLLOWUP_STEPS: tuple[str, ...] = (
    "CLASSIFYING",
    "AWAITING_REQ_FORM",
    "USE_CASE_SELECTION",
    "CLARIFYING",
)

_HANDOFF_REPLIES: dict[str, str] = {
    "CUSTOMER_REQUESTED_HUMAN": (
        "No problem! I've looped in Angad directly and he will reach out shortly. Reply STOP to opt out."
    ),
    "CUSTOMER_FRUSTRATED": (
        "Sorry for the friction. I've escalated your thread directly to Angad who will follow up shortly. Reply STOP to opt out."
    ),
}


@dataclass
class EngineTurnResult:
    reply: str
    llm_called: bool
    handed_off: bool = False
    handoff_reason: Optional[str] = None


def build_form_url(client_type: str, token: str, settings: Optional[Settings] = None) -> str:
    cfg = settings or get_settings()
    segment = "individual" if client_type == "individual" else "org"
    return f"{cfg.effective_public_base_url}/req/{segment}/{token}"


def build_quote_url(token: str, settings: Optional[Settings] = None) -> str:
    cfg = settings or get_settings()
    return f"{cfg.effective_public_base_url}/quote/{token}"


def handoff_to_human(
    db: Session,
    conversation: Conversation,
    reason: str,
    summary: str,
) -> tuple[Handoff, str]:
    """Transition conversation to HANDED_OFF, persist Handoff row, and return plain-text SMS."""
    conversation.workflow_step = "HANDED_OFF"
    conversation.updated_at = utcnow()

    state_snapshot = {
        "client_type": conversation.client_type,
        "selected_use_cases": (conversation.collected_fields or {}).get("selected_use_case_ids", []),
    }
    full_summary = (
        f"Reason: {reason} | Phone: {conversation.phone_masked} | "
        f"Details: {summary} | State: {state_snapshot}"
    )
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


def _short_uc_name(name: str, max_chars: int = 24) -> str:
    if len(name) <= max_chars:
        return name
    cut = name[: max_chars - 1].rsplit(" ", 1)[0]
    return cut if len(cut) >= 10 else name[:max_chars]


def format_use_case_shortlist_sms(use_cases: list[UseCaseRecord]) -> str:
    """Format numbered Org shortlist strictly <= 160 chars plain text."""
    numbered = " ".join(f"{i}) {_short_uc_name(uc.name, 22)}" for i, uc in enumerate(use_cases[:3], start=1))
    msg = f"Selected Use Cases: {numbered}. Reply with numbers (e.g. 1,2) or ALL to confirm."
    return format_sms(msg, max_len=160)


def format_clarifying_sms(questions: list[str], prefix: str = "Quick sizing Q:") -> str:
    """Format 1-2 clarifying questions strictly <= 160 chars plain text."""
    if not questions:
        return format_sms(
            f"{prefix} Roughly how many monthly queries/messages and do you prefer cloud or private LLM hosting?",
            max_len=160,
        )
    first = f"{prefix} {questions[0]}".strip()
    if len(questions) >= 2:
        combined = f"{first} Also: {questions[1]}"
        if len(combined) <= 160:
            return format_sms(combined, max_len=160)
    return format_sms(first, max_len=160)


def format_quote_sms(
    *,
    quote: Quote,
    additional_use_cases: list[UseCaseRecord],
    settings: Optional[Settings] = None,
) -> str:
    """Format concise <= 320-char plain-text quote SMS with URL and additional use cases."""
    quote_url = build_quote_url(quote.token, settings)
    heading = (
        "Additional use cases proposed"
        if quote.client_type == "individual"
        else "Additional use cases to explore"
    )
    extra_names = ", ".join(_short_uc_name(uc.name, 26) for uc in additional_use_cases[:2]) or "Custom roadmap"
    msg = (
        f"Quote {quote.quote_ref}: Tech ${quote.monthly_tech_low_usd:,}-${quote.monthly_tech_high_usd:,}/mo "
        f"(est ${quote.monthly_tech_est_usd:,}), Build ${quote.onetime_build_usd:,} "
        f"(+${quote.monthly_retainer_usd:,}/mo opt retainer). "
        f"Details: {quote_url} {heading}: {extra_names}."
    )
    return format_sms_auto(msg)


def _save_state_fields(conversation: Conversation, updates: dict[str, Any]) -> None:
    merged = dict(conversation.collected_fields or {})
    merged.update(updates)
    conversation.collected_fields = merged
    flag_modified(conversation, "collected_fields")
    conversation.updated_at = utcnow()


def _create_quote_and_finish(
    db: Session,
    conversation: Conversation,
    *,
    settings: Optional[Settings] = None,
) -> tuple[Quote, str]:
    """Run pure-Python pricing_engine, persist Quote, transition to QUOTED, return SMS."""
    cfg = settings or get_settings()
    state = dict(conversation.collected_fields or {})
    client_type: ClientType = "organization" if conversation.client_type == "organization" else "individual"
    catalog_map = get_use_case_map()

    selected_ids = list(state.get("confirmed_use_case_ids") or state.get("selected_use_case_ids") or [])
    additional_ids = list(state.get("additional_use_case_ids") or [])

    selected_ucs = [catalog_map[uid] for uid in selected_ids if uid in catalog_map]
    if not selected_ucs:
        selected_ucs = list(catalog_map.values())[:2]
    additional_ucs = [
        catalog_map[uid]
        for uid in additional_ids
        if uid in catalog_map and uid not in {u.id for u in selected_ucs}
    ]
    if not additional_ucs:
        selected_set = {u.id for u in selected_ucs}
        additional_ucs = [uc for uc in catalog_map.values() if uc.id not in selected_set][:2]

    sizing = SizingParameters.model_validate(state.get("sizing_params") or {})
    calc = calculate_quote(
        client_type=client_type,
        selected_use_cases=selected_ucs,
        additional_use_cases=additional_ucs,
        sizing_params=sizing,
    )

    quote_token = secrets.token_urlsafe(12)
    prefix = "IND" if client_type == "individual" else "ORG"
    quote_ref = f"AAS-{prefix}-{uuid.uuid4().hex[:6].upper()}"

    quote = Quote(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        token=quote_token,
        quote_ref=quote_ref,
        client_type=client_type,
        selected_use_cases=[uc.model_dump() for uc in calc.selected_use_cases],
        additional_use_cases=[uc.model_dump() for uc in calc.additional_use_cases],
        sizing_params=calc.sizing_params.model_dump(),
        tech_stack_breakdown=[li.model_dump() for li in calc.tech_stack_breakdown],
        service_fee_breakdown=[li.model_dump() for li in calc.service_fee_breakdown],
        monthly_tech_low_usd=calc.monthly_tech_low_usd,
        monthly_tech_high_usd=calc.monthly_tech_high_usd,
        monthly_tech_est_usd=calc.monthly_tech_est_usd,
        onetime_build_usd=calc.onetime_build_usd,
        monthly_retainer_usd=calc.monthly_retainer_usd,
    )
    db.add(quote)

    conversation.quote_token = quote_token
    conversation.workflow_step = "QUOTED"
    _save_state_fields(
        conversation,
        {
            "quote_ref": quote_ref,
            "quote_token": quote_token,
            "sizing_params": calc.sizing_params.model_dump(),
            "monthly_tech_low_usd": calc.monthly_tech_low_usd,
            "monthly_tech_high_usd": calc.monthly_tech_high_usd,
            "monthly_tech_est_usd": calc.monthly_tech_est_usd,
            "onetime_build_usd": calc.onetime_build_usd,
            "monthly_retainer_usd": calc.monthly_retainer_usd,
            "pending_sms_delivered": True,
        },
    )
    db.commit()
    db.refresh(quote)

    reply = format_quote_sms(quote=quote, additional_use_cases=calc.additional_use_cases, settings=cfg)
    return quote, reply


def handle_form_submission(
    db: Session,
    conversation: Conversation,
    *,
    client_type: ClientType,
    payload: dict[str, Any],
    settings: Optional[Settings] = None,
    llm_client: Optional[LLMClient] = None,
) -> tuple[RequirementsSubmission, str]:
    """Process submitted web requirements form, run RAG + LLM analysis, and advance state."""
    rag_matches, analysis = analyze_requirements_submission(
        client_type=client_type,
        submission=payload,
        llm_client=llm_client,
    )

    sub_token = conversation.form_token or secrets.token_urlsafe(12)
    existing_sub = db.scalar(
        select(RequirementsSubmission).where(RequirementsSubmission.token == sub_token)
    )
    if existing_sub is not None:
        existing_sub.payload = payload
        existing_sub.rag_matches = rag_matches
        existing_sub.analysis = analysis.model_dump()
        existing_sub.submitted_at = utcnow()
        submission = existing_sub
    else:
        submission = RequirementsSubmission(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            token=sub_token,
            client_type=client_type,
            payload=payload,
            rag_matches=rag_matches,
            analysis=analysis.model_dump(),
        )
        db.add(submission)

    catalog_map = get_use_case_map()
    selected_ucs = [catalog_map[uid] for uid in analysis.selected_use_case_ids if uid in catalog_map]

    if client_type == "individual":
        next_step = "CLARIFYING"
        next_sms = format_clarifying_sms(
            analysis.clarifying_questions,
            prefix="Thanks for your form! Quick sizing Q:",
        )
    else:
        next_step = "USE_CASE_SELECTION"
        next_sms = format_use_case_shortlist_sms(selected_ucs)

    conversation.client_type = client_type
    conversation.workflow_step = next_step
    _save_state_fields(
        conversation,
        {
            "form_submitted": True,
            "selected_use_case_ids": analysis.selected_use_case_ids,
            "confirmed_use_case_ids": (
                analysis.selected_use_case_ids if client_type == "individual" else []
            ),
            "additional_use_case_ids": analysis.additional_use_case_ids,
            "clarifying_questions": analysis.clarifying_questions,
            "clarifying_turns": 0,
            "sizing_params": analysis.sizing.model_dump(),
            "pending_sms_prompt": next_sms,
            "pending_sms_delivered": False,
        },
    )
    db.commit()
    db.refresh(submission)

    logger.info(
        "Processed requirements web form submission and RAG analysis",
        extra={
            "conversation_id": str(conversation.id),
            "tenant_id": conversation.tenant_id,
            "workflow_step": conversation.workflow_step,
            "client_type": client_type,
            "llm_called": True,
            "event": "form_submitted",
        },
    )
    return submission, next_sms


def build_followup_nudge(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    """Build a polite plain-text follow-up nudge for an idle active conversation."""
    step = conversation.workflow_step
    if step == "CLASSIFYING":
        return format_sms(
            "Checking in from Angad AI Services! Reply with your approx team size (<=10 or >10 users) to get your tailored form.",
            max_len=160,
        )
    if step == "AWAITING_REQ_FORM" and conversation.form_token:
        url = build_form_url(conversation.client_type or "individual", conversation.form_token, settings)
        return format_sms_auto(
            f"Friendly reminder from Angad AI Services: complete your short intake form to get your AI quote: {url}"
        )
    if step == "USE_CASE_SELECTION":
        return format_sms(
            "Checking in on your Angad AI Services shortlist! Reply with the use-case numbers you want (e.g. 1,2) or ALL.",
            max_len=160,
        )
    return format_sms(
        "Checking in from Angad AI Services! Reply to our quick sizing question so we can send your itemized quote.",
        max_len=160,
    )


def build_opt_in_resume_reply(conversation: Conversation, settings: Optional[Settings] = None) -> str:
    """Build a deterministic resume SMS when a user texts START after opting out."""
    step = conversation.workflow_step
    if step == "QUOTED" and conversation.quote_token:
        url = build_quote_url(conversation.quote_token, settings)
        return format_sms_auto(f"Welcome back! Your Angad AI Services quote is ready here: {url}")
    if step == "HANDED_OFF":
        return format_sms("Welcome back! Your inquiry is with Angad, who will follow up shortly.", max_len=160)
    if step == "AWAITING_REQ_FORM" and conversation.form_token:
        url = build_form_url(conversation.client_type or "individual", conversation.form_token, settings)
        return format_sms_auto(f"Welcome back! Complete your intake form here to continue: {url}")
    if step == "USE_CASE_SELECTION":
        return format_sms("Welcome back! Reply with your selected use-case numbers (e.g. 1,2) or ALL to continue.", max_len=160)
    if step == "CLARIFYING":
        return format_sms("Welcome back! Reply with your expected monthly volume and hosting preference to get your quote.", max_len=160)
    return format_sms(
        "Welcome back to Angad AI Services! Reply with your approx team size (<=10 or >10 users) to continue.",
        max_len=160,
    )


def process_conversation_turn(
    db: Session,
    conversation: Conversation,
    inbound_text: str,
    *,
    settings: Optional[Settings] = None,
    llm_client: Optional[LLMClient] = None,
) -> EngineTurnResult:
    """Execute one deterministic state-machine turn for an OPTED_IN conversation."""
    cfg = settings or get_settings()
    step = conversation.workflow_step

    # 1. HANDED_OFF: log & acknowledge without further LLM calls
    if step == "HANDED_OFF":
        reason = _latest_handoff_reason(db, conversation.id)
        return EngineTurnResult(
            reply=format_sms(
                "Your thread is already with Angad, who will reach out directly shortly. Reply STOP to opt out.",
                max_len=160,
            ),
            llm_called=False,
            handed_off=True,
            handoff_reason=reason,
        )

    # 2. Global deterministic human/frustration escalation guard across all active states
    det_handoff = detect_handoff_intent(inbound_text)
    if det_handoff is not None:
        reason, summary = det_handoff
        _, reply = handoff_to_human(db, conversation, reason, summary)
        return EngineTurnResult(
            reply=reply,
            llm_called=False,
            handed_off=True,
            handoff_reason=reason,
        )

    # 3. QUOTED: confirm existing quote URL without resuming intake
    if step == "QUOTED":
        quote_ref = (conversation.collected_fields or {}).get("quote_ref", "on file")
        url = build_quote_url(conversation.quote_token, cfg) if conversation.quote_token else cfg.effective_public_base_url
        return EngineTurnResult(
            reply=format_sms_auto(
                f"Your Angad AI Services quote ({quote_ref}) is ready: {url} Reply HUMAN to speak with Angad or STOP to opt out."
            ),
            llm_called=False,
            handed_off=False,
        )

    # 4. INITIAL_CONTACT -> CLASSIFYING (deterministic, 0 LLM calls)
    if step == "INITIAL_CONTACT":
        conversation.workflow_step = "CLASSIFYING"
        conversation.updated_at = utcnow()
        db.commit()
        welcome = (
            f"Welcome to Angad AI Services! Learn about Angad: {cfg.background_url} "
            "Are you a business owner or an individual requiring AI Enablement Services? "
            "Reply with your approximate team size (<=10 users or >10 users)."
        )
        return EngineTurnResult(
            reply=format_sms_auto(welcome),
            llm_called=False,
        )

    # 5. CLASSIFYING -> AWAITING_REQ_FORM
    if step == "CLASSIFYING":
        client_type, team_size = classify_client_type_deterministic(inbound_text)
        llm_used = False
        if client_type is None:
            client = llm_client or LLMClient(cfg)
            result = client.classify_client(inbound_text, _recent_history(db, conversation.id))
            llm_used = True
            if result.human_requested:
                _, reply = handoff_to_human(db, conversation, "CUSTOMER_REQUESTED_HUMAN", "LLM detected direct human request.")
                return EngineTurnResult(reply=reply, llm_called=True, handed_off=True, handoff_reason="CUSTOMER_REQUESTED_HUMAN")
            if result.frustrated:
                _, reply = handoff_to_human(db, conversation, "CUSTOMER_FRUSTRATED", "LLM detected frustrated client.")
                return EngineTurnResult(reply=reply, llm_called=True, handed_off=True, handoff_reason="CUSTOMER_FRUSTRATED")
            client_type = result.client_type
            team_size = result.team_size

        if client_type not in {"individual", "organization"}:
            return EngineTurnResult(
                reply=format_sms(
                    "Could you share your approximate team size? Reply <=10 users (individual/small team) or >10 users (organization).",
                    max_len=160,
                ),
                llm_called=llm_used,
            )

        form_token = secrets.token_urlsafe(12)
        conversation.client_type = client_type
        conversation.form_token = form_token
        conversation.workflow_step = "AWAITING_REQ_FORM"
        _save_state_fields(
            conversation,
            {"client_type": client_type, "team_size_hint": team_size, "form_token": form_token},
        )
        db.commit()

        form_url = build_form_url(client_type, form_token, cfg)
        label = "Individual / Small Team (<=10)" if client_type == "individual" else "Organization (>10)"
        reply = (
            f"Great - {label} track! Fill out your quick AI requirements form here: {form_url} "
            "Once submitted, text DONE if you don't receive an automatic follow-up."
        )
        return EngineTurnResult(reply=format_sms_auto(reply), llm_called=llm_used)

    # 6. AWAITING_REQ_FORM: remind with link until web form is submitted
    if step == "AWAITING_REQ_FORM":
        token = conversation.form_token or secrets.token_urlsafe(12)
        if not conversation.form_token:
            conversation.form_token = token
            db.commit()
        url = build_form_url(conversation.client_type or "individual", token, cfg)
        return EngineTurnResult(
            reply=format_sms_auto(
                f"We haven't received your requirements form yet. Please complete it here: {url} then text DONE."
            ),
            llm_called=False,
        )

    state = dict(conversation.collected_fields or {})

    # A queued or previously returned prompt can still fail to reach the handset.
    replay_requested = inbound_text.strip().upper() in {"DONE", "SUBMITTED", "READY", "NEXT"}
    if replay_requested and step in {"USE_CASE_SELECTION", "CLARIFYING"}:
        prompt_sms = state.get("pending_sms_prompt")
        if step == "CLARIFYING":
            turns_completed = int(state.get("clarifying_turns") or 0)
            questions = state.get("clarifying_questions") or []
            if turns_completed:
                # The exact follow-up question is recorded in the outbound history.
                # STOP/START acknowledgements and replay requests have llm_called=False.
                prompt_sms = db.scalar(
                    select(Message.body)
                    .where(
                        Message.conversation_id == conversation.id,
                        Message.direction == "OUTBOUND",
                        Message.llm_called.is_(True),
                    )
                    .order_by(Message.created_at.desc())
                    .limit(1)
                ) or format_clarifying_sms(questions[turns_completed:])
            elif conversation.client_type == "organization":
                prompt_sms = format_clarifying_sms(questions, prefix="Confirmed! Quick sizing Q:")
        if prompt_sms:
            if not state.get("pending_sms_delivered"):
                _save_state_fields(conversation, {"pending_sms_delivered": True})
                db.commit()
            return EngineTurnResult(reply=format_sms_auto(prompt_sms), llm_called=False)

    # 7. USE_CASE_SELECTION (Organization path only) -> CLARIFYING
    if step == "USE_CASE_SELECTION":
        candidates = list(state.get("selected_use_case_ids") or [])
        confirmed = parse_use_case_selection(inbound_text, candidates)
        if not confirmed:
            catalog_map = get_use_case_map()
            ucs = [catalog_map[uid] for uid in candidates if uid in catalog_map]
            return EngineTurnResult(reply=format_use_case_shortlist_sms(ucs), llm_called=False)

        sub = db.scalar(
            select(RequirementsSubmission)
            .where(RequirementsSubmission.conversation_id == conversation.id)
            .order_by(RequirementsSubmission.submitted_at.desc())
            .limit(1)
        )
        sub_payload = sub.payload if sub else {}
        plan = generate_org_clarifications(
            submission=sub_payload,
            confirmed_use_case_ids=confirmed,
            llm_client=llm_client,
        )

        conversation.workflow_step = "CLARIFYING"
        _save_state_fields(
            conversation,
            {
                "confirmed_use_case_ids": confirmed,
                "clarifying_questions": plan.clarifying_questions,
                "clarifying_turns": 0,
                "pending_sms_delivered": True,
            },
        )
        db.commit()

        return EngineTurnResult(
            reply=format_clarifying_sms(plan.clarifying_questions, prefix="Confirmed! Quick sizing Q:"),
            llm_called=True,
        )

    # 8. CLARIFYING (Both paths) -> 1-3 turns -> deterministic pricing -> QUOTED
    if step == "CLARIFYING":
        client_type_val: ClientType = (
            "organization" if conversation.client_type == "organization" else "individual"
        )
        current_sizing = SizingParameters.model_validate(state.get("sizing_params") or {})
        pending_qs = list(state.get("clarifying_questions") or [])
        turns_completed = int(state.get("clarifying_turns") or 0)

        client = llm_client or LLMClient(cfg)
        clar_res = client.process_clarification_turn(
            user_text=inbound_text,
            client_type=client_type_val,
            pending_questions=pending_qs,
            current_sizing=current_sizing,
            turns_completed=turns_completed,
            recent_history=_recent_history(db, conversation.id),
        )

        if clar_res.human_requested:
            _, reply = handoff_to_human(db, conversation, "CUSTOMER_REQUESTED_HUMAN", "Client requested Angad during clarification.")
            return EngineTurnResult(reply=reply, llm_called=True, handed_off=True, handoff_reason="CUSTOMER_REQUESTED_HUMAN")
        if clar_res.frustrated:
            _, reply = handoff_to_human(db, conversation, "CUSTOMER_FRUSTRATED", "Client expressed frustration during clarification.")
            return EngineTurnResult(reply=reply, llm_called=True, handed_off=True, handoff_reason="CUSTOMER_FRUSTRATED")

        # Merge newly extracted sizing parameters deterministically
        updates: dict[str, Any] = {}
        if clar_res.monthly_volume is not None:
            updates["monthly_volume"] = max(100, clar_res.monthly_volume)
            updates["volume_bucket"] = resolve_volume_bucket(updates["monthly_volume"])
        if clar_res.integrations_count is not None:
            updates["integrations_count"] = max(0, min(30, clar_res.integrations_count))
        if clar_res.hosting_mode is not None:
            updates["hosting_mode"] = clar_res.hosting_mode
        if clar_res.compliance_flags:
            merged_flags = sorted(set(current_sizing.compliance_flags) | set(clar_res.compliance_flags))
            updates["compliance_flags"] = merged_flags
            if "private_llm" in merged_flags:
                updates["hosting_mode"] = "private_llm"
        if clar_res.timeline:
            updates["timeline"] = clar_res.timeline

        updated_sizing = current_sizing.model_copy(update=updates)
        new_turns = turns_completed + 1
        answers = list(state.get("clarifying_answers") or [])
        answers.append(inbound_text.strip())

        _save_state_fields(
            conversation,
            {
                "sizing_params": updated_sizing.model_dump(),
                "clarifying_turns": new_turns,
                "clarifying_answers": answers,
                "pending_sms_delivered": True,
            },
        )
        db.commit()

        # Ready to quote once LLM confirms sizing resolved or after 3 clarifying turns
        if clar_res.ready_to_quote or new_turns >= 3:
            _, quote_sms = _create_quote_and_finish(db, conversation, settings=cfg)
            return EngineTurnResult(reply=quote_sms, llm_called=True, handed_off=False)

        next_q = clar_res.next_question or (
            pending_qs[new_turns] if new_turns < len(pending_qs) else "Any hosting/compliance constraints or target launch timeline?"
        )
        return EngineTurnResult(reply=format_sms(next_q, max_len=160), llm_called=True, handed_off=False)

    # Defensive fallback for any unknown legacy workflow_step (e.g., old COLLECTING row in live DB)
    conversation.workflow_step = "CLASSIFYING"
    conversation.updated_at = utcnow()
    db.commit()
    return EngineTurnResult(
        reply=format_sms_auto(
            f"Welcome to Angad AI Services! Learn about Angad: {cfg.background_url} "
            "Reply with your approximate team size (<=10 users or >10 users)."
        ),
        llm_called=False,
    )

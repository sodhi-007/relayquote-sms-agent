"""Proposal versions: store, render (web page and PDF), summarise and deliver to the client."""

from __future__ import annotations

import hashlib
import html
import json
import secrets
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import Conversation, Job, Message, Proposal, utcnow
from app.rules import can_send, decrypt_phone, format_sms_auto, get_logger
from app.schemas import IntakeRecord, ProposalDraft, ProposalPricing, SpecificRequest

logger = get_logger("angad_ai.proposals")

ACCEPT_BUTTON = ("proposal_accept", "Accept")
CHANGES_BUTTON = ("proposal_changes", "Request changes")
DECLINE_BUTTON = ("proposal_decline", "Not interested")
BUTTONS_PROMPT = "Would you like to go ahead with this proposal?"
PROPOSAL_BUTTONS = [ACCEPT_BUTTON, CHANGES_BUTTON, DECLINE_BUTTON]
CONFIRM_BUTTON = ("scope_confirm", "CONFIRM")
CLOSE_YES_BUTTON = ("close_yes", "Yes, close it")
CLOSE_NO_BUTTON = ("close_no", "No, keep it open")

OUTCOME_LABELS = {"done": "Done", "partly": "Partly done", "not_possible": "Not possible"}

STATUS_LABELS = {
    "covered": "Covered",
    "covered_with_constraint": "Covered, with a condition",
    "not_feasible_now": "Not feasible yet",
}
COMPONENT_LABELS = {
    "llm_fast": "fast AI model",
    "llm_frontier": "advanced AI model",
    "postgres_pgvector": "searchable knowledge base",
    "webhook_integrations": "connectors to your tools",
    "ocr_api": "document reading (OCR)",
    "tts_voice": "voice",
    "twilio_sms": "SMS / WhatsApp messaging",
}


class PdfUnavailable(RuntimeError):
    """The PDF engine (WeasyPrint and its system libraries) is not installed."""


# ---------------------------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------------------------


def content_hash(requests: list[dict], draft: dict, pricing: dict) -> str:
    blob = json.dumps({"requests": requests, "draft": draft, "pricing": pricing}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def proposal_for_job(db: Session, job_id: uuid.UUID) -> Optional[Proposal]:
    return db.scalar(select(Proposal).where(Proposal.job_id == job_id))


def latest_proposal(db: Session, conversation_id: uuid.UUID) -> Optional[Proposal]:
    return db.scalar(
        select(Proposal)
        .where(Proposal.conversation_id == conversation_id, Proposal.status != "DISCARDED")
        .order_by(Proposal.version.desc())
    )


def create_proposal(
    db: Session,
    conversation: Conversation,
    job: Optional[Job],
    intake: IntakeRecord,
    draft: ProposalDraft,
    pricing: ProposalPricing,
    audit: dict,
    *,
    ref: Optional[str] = None,
) -> Proposal:
    """Store a new READY version. A revision passes the first version's ``ref`` to keep it."""
    version = (
        db.scalar(select(func.max(Proposal.version)).where(Proposal.conversation_id == conversation.id)) or 0
    ) + 1
    requests = [r.model_dump() for r in intake.specific_requests]
    draft_data = draft.model_dump()
    pricing_data = pricing.model_dump()
    proposal = Proposal(
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        job_id=job.id if job else None,
        version=version,
        status="READY",
        token=secrets.token_urlsafe(16),
        ref=ref or f"AAS-P-{secrets.token_hex(3).upper()}",
        business_name=(intake.business_name or "")[:160],
        requests=requests,
        draft=draft_data,
        pricing=pricing_data,
        audit=audit,
        content_hash=content_hash(requests, draft_data, pricing_data),
    )
    db.add(proposal)
    db.commit()
    return proposal


def all_request_ids(db: Session, conversation_id: uuid.UUID) -> set[str]:
    """Every request id used in any version, so a new request never reuses a withdrawn one's id."""
    ids: set[str] = set()
    for requests in db.scalars(select(Proposal.requests).where(Proposal.conversation_id == conversation_id)):
        ids.update(str(r.get("id")) for r in requests or [])
    return ids


def build_proposal_url(proposal: Proposal, settings: Optional[Settings] = None, pdf: bool = False) -> str:
    cfg = settings or get_settings()
    return f"{cfg.effective_public_base_url}/proposal/{proposal.token}{'.pdf' if pdf else ''}"


def pdf_filename(proposal: Proposal) -> str:
    return f"{proposal.ref}-v{proposal.version}.pdf"


# ---------------------------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------------------------

_CSS = """
@page { size: A4; margin: 18mm 16mm; @bottom-right { content: counter(page) " / " counter(pages); font-size: 9pt; color: #64748b; } }
* { box-sizing: border-box; }
body { font-family: "Helvetica Neue", Helvetica, Arial, "DejaVu Sans", sans-serif; color: #0f172a; font-size: 10.5pt; line-height: 1.5; margin: 0; background: #fff; }
.page { max-width: 820px; margin: 0 auto; padding: 28px 22px 40px; }
.cover { border-bottom: 3px solid #0f766e; padding-bottom: 14px; margin-bottom: 18px; }
.brand { color: #0f766e; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; font-size: 9.5pt; }
h1 { font-family: Georgia, "DejaVu Serif", serif; font-weight: 500; line-height: 1.15; color: #183a37; font-size: 26pt; margin: 6px 0 4px; }
.meta { color: #475569; font-size: 9.5pt; }
h2 { font-size: 13pt; margin: 22px 0 8px; color: #0f172a; border-left: 4px solid #0f766e; padding-left: 8px; }
h3 { font-size: 11pt; margin: 0 0 4px; }
table { width: 100%; border-collapse: collapse; margin: 6px 0 4px; page-break-inside: auto; }
th, td { text-align: left; vertical-align: top; padding: 6px 8px; border-bottom: 1px solid #e2e8f0; }
th { background: #f1f5f9; font-size: 9pt; text-transform: uppercase; letter-spacing: .03em; color: #334155; }
tr { page-break-inside: avoid; }
td.num, th.num { text-align: right; white-space: nowrap; }
.tag { display: inline-block; padding: 1px 7px; border-radius: 10px; font-size: 8.5pt; font-weight: 600; white-space: nowrap; }
.covered { background: #dcfce7; color: #166534; }
.covered_with_constraint { background: #fef3c7; color: #92400e; }
.not_feasible_now, .not_possible { background: #fee2e2; color: #991b1b; }
.done { background: #dcfce7; color: #166534; }
.partly { background: #fef3c7; color: #92400e; }
.notice { background: #fff7ed; border: 1px solid #fed7aa; color: #9a3412; border-radius: 8px; padding: 10px 14px; margin: 0 0 14px; }
.uc { border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; margin: 8px 0; page-break-inside: avoid; }
.uc .phase { float: right; font-size: 8.5pt; color: #0f766e; font-weight: 700; }
.muted { color: #64748b; font-size: 9.5pt; }
.total td { font-weight: 700; border-top: 2px solid #0f172a; }
.box { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 14px; margin-top: 8px; }
ul { margin: 4px 0 4px 18px; padding: 0; }
.actions { margin: 0 0 16px; }
.actions a { display: inline-block; background: #0f766e; color: #fff; text-decoration: none; padding: 8px 14px; border-radius: 6px; font-weight: 600; }
.disclaimer { margin-top: 26px; font-size: 8.5pt; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 8px; }
.decision { display: table; width: 100%; margin: 14px 0; background: #eef6f3; border-left: 4px solid #0f766e; }
.decision > div { display: table-cell; width: 50%; padding: 10px 14px; vertical-align: top; }
.decision strong { display: block; font-size: 16pt; color: #183a37; }
.scope { padding-left: 16px; border-left: 1px solid #b2ccc3; }
.scope li { padding-bottom: 3px; }
.requests td:first-child { width: 38%; }
.requests td { overflow-wrap: anywhere; }
.requests .tag { margin-bottom: 5px; }
.uc p { margin: 4px 0; }
h2, h3 { break-after: avoid; }
thead { display: table-header-group; }
@media screen and (max-width: 550px) {
  .page { padding: 20px 12px; }
  .decision > div { display: block; width: 100%; }
  .requests td:first-child { width: 33%; }
  td, th { padding: 5px; overflow-wrap: anywhere; }
}
@media print {
  body { font-size: 10pt; line-height: 1.4; }
  h2 { margin: 15px 0 6px; }
  .box p { margin: 5px 0; }
  .page { max-width: none; padding: 0; }
  .actions { display: none; }
  .decision { break-inside: avoid; }
}
"""


def _e(text: object) -> str:
    return html.escape(str(text or ""), quote=True)


def _money(amount: int) -> str:
    return f"${amount:,}"


def _li(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{_e(i)}</li>" for i in items) + "</ul>" if items else "<p class='muted'>None.</p>"


def render_proposal_html(
    proposal: Proposal,
    settings: Optional[Settings] = None,
    *,
    for_pdf: bool = False,
    notice_html: str = "",
) -> str:
    """``notice_html`` (already escaped) is shown at the top, e.g. "replaced by version 3"."""
    cfg = settings or get_settings()
    draft = ProposalDraft.model_validate(proposal.draft)
    pricing = ProposalPricing.model_validate(proposal.pricing)
    requests = [SpecificRequest.model_validate(r) for r in proposal.requests or []]
    created: datetime = proposal.created_at or utcnow()
    uc_names = {uc.ref: uc.name for uc in draft.use_cases}
    title = proposal.business_name or "Your business"

    parts: list[str] = [
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'/>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'/>",
        f"<title>{_e(proposal.ref)} - AI proposal for {_e(title)}</title><style>{_CSS}</style></head><body><div class='page'>",
        "<div class='cover'><div class='brand'>Angad AI Services</div>",
        f"<h1>AI proposal for {_e(title)}</h1>",
        f"<div class='meta'>Reference {_e(proposal.ref)} &middot; Version {proposal.version} &middot; {created:%B %d, %Y}</div></div>",
    ]
    if notice_html:
        parts.append(f"<div class='notice'>{notice_html}</div>")
    if not for_pdf:
        parts.append(
            f"<div class='actions'><a href='{_e(build_proposal_url(proposal, cfg, pdf=True))}'>Download PDF</a></div>"
        )

    parts.append(
        f"<h2>Recommendation</h2><p>{_e(draft.executive_summary)}</p>"
        f"<div class='decision'><div>Phase 1 build &middot; {_e(pricing.currency)}"
        f"<strong>{_money(pricing.phase1_build_usd)}</strong>One-time estimate</div>"
        f"<div>Estimated running costs &middot; {_e(pricing.currency)}"
        f"<strong>{_money(pricing.monthly_low_usd)} to {_money(pricing.monthly_high_usd)}</strong>Per month</div></div>"
        f"<h2>Phase 1 deliverables</h2><div class='scope'>{_li(draft.phase1_deliverables)}</div>"
    )

    audit = proposal.audit or {}
    changes = {str(c.get("id")): str(c.get("text") or "") for c in audit.get("requested_changes") or []}
    dropped = list(audit.get("dropped_requests") or [])
    added = list(audit.get("added_requests") or [])
    if draft.revision_notes or dropped or added:
        rows = [
            f"<tr><td><strong>{_e(n.change_id)}</strong></td><td>{_e(changes.get(n.change_id, ''))}</td>"
            f"<td><span class='tag {_e(n.outcome)}'>{_e(OUTCOME_LABELS[n.outcome])}</span></td><td>{_e(n.explanation)}</td></tr>"
            for n in draft.revision_notes
        ]
        rows += [
            f"<tr><td><strong>{_e(a.get('id'))}</strong></td><td>{_e(a.get('text'))}</td>"
            "<td><span class='tag done'>Added</span></td><td>Added as a new request; see how it is handled under "
            "Your requests.</td></tr>"
            for a in added
        ]
        rows += [
            f"<tr><td><strong>{_e(d.get('id'))}</strong></td><td>{_e(d.get('text'))}</td>"
            "<td><span class='tag partly'>Removed</span></td><td>Removed at your request.</td></tr>"
            for d in dropped
        ]
        parts.append(
            f"<h2>What changed in version {proposal.version}</h2><table><thead><tr><th>#</th><th>You asked</th>"
            f"<th>Outcome</th><th>What we did</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )

    if requests:
        by_id = {c.request_id: c for c in draft.request_coverage}
        rows = []
        for req in requests:
            cov = by_id.get(req.id)
            if cov is None:
                continue
            handled = _e(cov.explanation)
            if cov.use_case_ref and cov.use_case_ref in uc_names:
                handled += f"<br/><span class='muted'>Use case: {_e(cov.use_case_ref)} {_e(uc_names[cov.use_case_ref])}</span>"
            if cov.alternative:
                handled += f"<br/><strong>Alternative:</strong> {_e(cov.alternative)}"
            rows.append(
                f"<tr><td><strong>{_e(req.id)}</strong><br/>{_e(req.text)}</td>"
                f"<td><span class='tag {_e(cov.status)}'>{_e(STATUS_LABELS[cov.status])}</span><br/>{handled}</td></tr>"
            )
        parts.append(
            "<h2>Your requests</h2><table class='requests'><thead><tr><th>You asked for</th>"
            f"<th>How it is handled</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )

    parts.append("<h2>Proposed use cases</h2>")
    for uc in sorted(draft.use_cases, key=lambda item: item.phase):
        parts.append(
            f"<div class='uc'><span class='phase'>{'PHASE 1' if uc.phase == 1 else 'OPTIONAL · PHASE 2'}</span><h3>{_e(uc.ref)}. {_e(uc.name)}</h3>"
            f"<p><strong>Problem it solves:</strong> {_e(uc.problem_solved)}</p>"
            f"<p><strong>How it works:</strong> {_e(uc.how_it_works)}</p>"
            f"<p class='muted'>Built with: {_e(', '.join(COMPONENT_LABELS.get(c, c) for c in uc.components))}"
            + (f" &middot; Connects to: {_e(', '.join(uc.integrations))}" if uc.integrations else "")
            + (f" &middot; Answers: {_e(', '.join(uc.addresses_requests))}" if uc.addresses_requests else "")
            + "</p></div>"
        )

    def _build_rows(phase: int) -> str:
        return "".join(
            f"<tr><td>{_e(i.item)}<br/><span class='muted'>{_e(i.detail)}</span></td><td class='num'>{_money(i.amount_usd)}</td></tr>"
            for i in pricing.build_items
            if i.phase == phase
        )

    parts.append(
        f"<h2>Pricing ({_e(pricing.currency)})</h2><table><thead><tr><th>Phase 1 build</th><th class='num'>Amount</th></tr></thead>"
        f"<tbody>{_build_rows(1)}<tr class='total'><td>Phase 1 subtotal</td><td class='num'>{_money(pricing.phase1_build_usd)}</td></tr></tbody></table>"
    )
    if pricing.later_phases_build_usd:
        parts.append(
            "<table><thead><tr><th>Later phases (optional)</th><th class='num'>Amount</th></tr></thead>"
            f"<tbody>{_build_rows(2)}<tr class='total'><td>Later phases subtotal</td><td class='num'>{_money(pricing.later_phases_build_usd)}</td></tr></tbody></table>"
        )
    parts.append(
        "<div class='box'>"
        f"<p><strong>Total build, all phases:</strong> {_money(pricing.total_build_usd)} one-time</p>"
        f"<p><strong>Running costs:</strong> about {_money(pricing.monthly_low_usd)} to {_money(pricing.monthly_high_usd)} per month "
        "(AI usage, hosting and third-party services, paid at cost)</p>"
        f"<p><strong>Optional support retainer:</strong> {_money(pricing.monthly_retainer_usd)} per month</p>"
        + "".join(f"<p class='muted'>{_e(n)}</p>" for n in pricing.notes)
        + "</div>"
    )

    parts.append(f"<h2>What we need from you and limits</h2>{_li(draft.constraints)}")
    if draft.assumptions:
        parts.append(f"<h2>Assumptions</h2>{_li(draft.assumptions)}")
    parts.append(
        "<h2>Next steps</h2><p>To go ahead, reply <strong>Accept</strong> in your chat, "
        "then reply <strong>CONFIRM</strong> to lock the Phase 1 scope. Angad will then send the contract. "
        "Want something different? Reply <strong>Request changes</strong> and describe it, and you will get an "
        "updated version.</p>"
    )
    if cfg.portfolio_url:
        parts.append(
            f"<p>Examples of previous work: <a href='{_e(cfg.portfolio_url)}'>{_e(cfg.portfolio_url)}</a></p>"
        )
    parts.append(
        "<p class='disclaimer'>This proposal was prepared automatically from the details you shared and is an estimate, "
        "not a contract. Scope and price are confirmed when Phase 1 is locked. Prices exclude applicable taxes.</p>"
        "</div></body></html>"
    )
    return "".join(parts)


def render_proposal_pdf(proposal: Proposal, settings: Optional[Settings] = None, notice_html: str = "") -> bytes:
    try:
        from weasyprint import HTML
    except (ImportError, OSError) as exc:  # OSError: pango/cairo system libraries missing
        raise PdfUnavailable(str(exc)) from exc
    return HTML(string=render_proposal_html(proposal, settings, for_pdf=True, notice_html=notice_html)).write_pdf()


# ---------------------------------------------------------------------------------------------
# Client message and delivery
# ---------------------------------------------------------------------------------------------


def proposal_summary(proposal: Proposal, settings: Optional[Settings] = None) -> str:
    """Short plain-text summary with the link (fits the 320-character limit)."""
    draft = ProposalDraft.model_validate(proposal.draft)
    pricing = ProposalPricing.model_validate(proposal.pricing)
    n_uc, n_req = len(draft.use_cases), len(proposal.requests or [])
    scope = f"{n_uc} use case{'s' if n_uc != 1 else ''}"
    if n_req:
        scope += " answering your request" if n_req == 1 else f" answering all {n_req} of your requests"
    url = build_proposal_url(proposal, settings)
    price = f"Phase 1 build {_money(pricing.phase1_build_usd)}"
    if pricing.later_phases_build_usd:
        price += f" ({_money(pricing.total_build_usd)} all phases)"
    monthly = f", running costs about {_money(pricing.monthly_low_usd)}-{_money(pricing.monthly_high_usd)}/mo"
    lead = "Your AI proposal is ready" if proposal.version == 1 else f"Your updated proposal (v{proposal.version}) is ready"
    text = f"{lead}: {scope}. {price}{monthly}. View it here: {url}"
    if len(text) > 320:
        text = f"{lead}: {scope}. {price}. View it here: {url}"
    return format_sms_auto(text)


def _record_outbound(db: Session, conversation: Conversation, message_id: str, body: str) -> None:
    db.add(
        Message(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            message_sid=message_id,
            direction="OUTBOUND",
            body=body,
            llm_called=True,
        )
    )


def deliver_proposal(
    db: Session, conversation: Conversation, proposal: Proposal, settings: Optional[Settings] = None
) -> bool:
    """Send the proposal on the client's channel. Returns True if anything was delivered.

    WhatsApp (Meta): the PDF as a document with the summary as caption, then the reply buttons.
    If the PDF can't be attached (no public HTTPS URL or no PDF engine), the summary is sent as
    text instead. Twilio SMS: the summary with the link. Web chat: nothing is pushed; the
    summary is kept as the pending prompt so DONE shows it.
    """
    from app.ingest import send_proactive_sms
    from app.whatsapp_cloud import (
        META_ROUTE_PREFIX,
        send_whatsapp_buttons,
        send_whatsapp_document,
        send_whatsapp_text,
    )

    cfg = settings or get_settings()
    if not can_send(conversation):
        return False  # kill switch: opted out, rejected or archived
    summary = proposal_summary(proposal, cfg)
    address = decrypt_phone(conversation.phone_encrypted, cfg) or ""

    if not address.startswith(META_ROUTE_PREFIX):
        return send_proactive_sms(db, conversation, summary, settings=cfg)

    recipient = address[len(META_ROUTE_PREFIX) :]
    caption = summary
    if cfg.portfolio_url:
        caption += f"\nExamples of my work: {cfg.portfolio_url}"
    message_id: Optional[str] = None
    pdf_url = build_proposal_url(proposal, cfg, pdf=True)
    if pdf_url.startswith("https://"):
        try:
            render_proposal_pdf(proposal, cfg)  # make sure Meta will be able to fetch it
            message_id = send_whatsapp_document(recipient, pdf_url, pdf_filename(proposal), caption, settings=cfg)
        except PdfUnavailable:
            logger.warning("PDF engine unavailable; sending the proposal link as text",
                           extra={"event": "proposal_pdf_unavailable", "conversation_id": str(conversation.id)})
    if message_id is None:
        message_id = send_whatsapp_text(recipient, caption, settings=cfg)
    if message_id is None:
        return False
    _record_outbound(db, conversation, message_id, caption)
    proposal.whatsapp_message_id = message_id

    buttons_id = send_whatsapp_buttons(recipient, BUTTONS_PROMPT, PROPOSAL_BUTTONS, settings=cfg)
    if buttons_id:
        _record_outbound(db, conversation, buttons_id, BUTTONS_PROMPT)
    db.commit()
    return True

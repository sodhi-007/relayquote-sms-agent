"""Web pages: live chat demo (/chat), business intake form (/intake/{token}), intake template
download, and legacy quote views (/quote/{token})."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import Acceptance, Conversation, Proposal, Quote, get_db
from app.engine import apply_intake
from app.ingest import send_proactive_sms
from app.intake import FIELD_LABELS, REQUIRED_INTAKE_FIELDS, extracted_from_form
from app.intake_docs import XLSX_MIME
from app.proposal_service import (
    PdfUnavailable,
    build_proposal_url,
    pdf_filename,
    render_proposal_html,
    render_proposal_pdf,
)
from app.rules import get_logger
from app.schemas import IntakeFormInput, QuoteDetailResponse

logger = get_logger("angad_ai.web")
router = APIRouter(tags=["web-forms"])

_CHAT_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>Angad AI Services — Your AI proposal in 30 minutes</title>
  <meta name="description" content="Tell us about your business and get a tailored AI automation proposal within 30 minutes."/>
  <style>
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f172a; color: #0f172a; display: flex; justify-content: center; min-height: 100vh;
    }
    .shell {
      width: 100%; max-width: 720px; height: 100vh; display: flex; flex-direction: column;
      background: #f8fafc; box-shadow: 0 20px 60px rgba(0,0,0,0.35);
    }
    header {
      background: #0f172a; color: #f8fafc; padding: 14px 18px;
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
    }
    header h1 { font-size: 1.05rem; margin: 0; }
    header .sub { font-size: 0.78rem; color: #94a3b8; margin-top: 2px; }
    .hdr-right { display: flex; align-items: center; gap: 8px; }
    .badge {
      background: #1e293b; color: #38bdf8; border: 1px solid #334155;
      padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 600;
    }
    .reset-btn {
      background: #334155; color: #f8fafc; border: 0; border-radius: 8px;
      padding: 6px 10px; font-size: 0.76rem; font-weight: 600; cursor: pointer;
    }
    .reset-btn:hover { background: #475569; }
    .wa-btn {
      background: #16a34a; color: #fff; border-radius: 8px; padding: 6px 10px;
      font-size: 0.76rem; font-weight: 600; text-decoration: none;
    }
    .wa-btn:hover { background: #15803d; }
    #messages {
      flex: 1; overflow-y: auto; padding: 18px 16px; display: flex; flex-direction: column; gap: 10px;
    }
    .msg {
      max-width: 82%; padding: 10px 14px; border-radius: 16px; font-size: 0.94rem;
      line-height: 1.45; word-wrap: break-word; white-space: pre-wrap;
    }
    .msg.user {
      align-self: flex-end; background: #2563eb; color: #fff; border-bottom-right-radius: 4px;
    }
    .msg.agent {
      align-self: flex-start; background: #fff; color: #0f172a;
      border: 1px solid #e2e8f0; border-bottom-left-radius: 4px;
    }
    .msg.sys {
      align-self: center; background: #e2e8f0; color: #475569; font-size: 0.78rem;
      padding: 5px 12px; border-radius: 999px;
    }
    .msg a { color: #1d4ed8; font-weight: 600; text-decoration: underline; }
    .meta { font-size: 0.7rem; color: #64748b; margin-top: 4px; }
    .chips {
      display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 14px;
      background: #f1f5f9; border-top: 1px solid #e2e8f0;
    }
    .chip {
      background: #fff; border: 1px solid #cbd5e1; color: #1e293b; border-radius: 999px;
      padding: 5px 11px; font-size: 0.78rem; cursor: pointer;
    }
    .chip:hover { background: #e2e8f0; }
    form.composer {
      display: flex; gap: 8px; padding: 12px 14px; background: #fff; border-top: 1px solid #e2e8f0;
    }
    form.composer input {
      flex: 1; padding: 11px 14px; border: 1px solid #cbd5e1; border-radius: 999px;
      font-size: 0.95rem; outline: none;
    }
    form.composer input:focus { border-color: #2563eb; }
    form.composer button {
      background: #2563eb; color: #fff; border: 0; border-radius: 999px;
      padding: 0 20px; font-weight: 600; font-size: 0.92rem; cursor: pointer;
    }
    form.composer button:disabled { opacity: 0.5; cursor: not-allowed; }
    footer {
      padding: 8px 14px 12px; background: #fff; font-size: 0.72rem; color: #64748b;
      display: flex; flex-wrap: wrap; gap: 4px 14px; justify-content: center;
    }
    footer a { color: #2563eb; text-decoration: none; font-weight: 600; }
  </style>
</head>
<body>
  <div class="shell">
    <header>
      <div>
        <h1>Angad AI Services</h1>
        <div class="sub">Tell us about your business, get a tailored AI proposal within 30 minutes</div>
      </div>
      <div class="hdr-right">
        <span id="stepBadge" class="badge">Getting started</span>
        <!--WHATSAPP_LINK-->
        <button id="resetBtn" class="reset-btn" type="button">New Chat</button>
      </div>
    </header>

    <div id="messages"></div>

    <div id="chips" class="chips"></div>

    <form id="composer" class="composer" autocomplete="off">
      <input id="msgInput" type="text" placeholder="Type your message..." maxlength="4000" required/>
      <button id="sendBtn" type="submit">Send</button>
    </form>
    <footer>
      <span>Automated assistant for Angad AI Services. Never share passwords or payment details here.</span>
      <!--PORTFOLIO_LINK-->
    </footer>
  </div>

  <script>
    const DEBUG = /*CHAT_DEBUG*/false;
    // What clients see instead of the internal workflow step.
    const STEP_LABELS = {
      INITIAL_CONTACT: "Getting started",
      AWAITING_INTAKE: "Your details",
      DRAFTING: "Preparing your proposal",
      PROPOSAL_SENT: "Proposal ready",
      REVISING: "Updating your proposal",
      AWAITING_SCOPE_CONFIRM: "Confirm scope",
      ACCEPTED: "Accepted",
      REJECTED: "Closed",
      ARCHIVED: "Closed",
      HANDED_OFF: "With Angad",
    };
    const messagesEl = document.getElementById("messages");
    const chipsEl = document.getElementById("chips");
    const stepBadge = document.getElementById("stepBadge");
    const formEl = document.getElementById("composer");
    const inputEl = document.getElementById("msgInput");
    const sendBtn = document.getElementById("sendBtn");
    const resetBtn = document.getElementById("resetBtn");

    // The chat ID stands in for a phone number. 32 random digits make it unguessable, so no one
    // can read or write someone else's demo chat.
    function newPhone() {
      const bytes = new Uint8Array(32);
      crypto.getRandomValues(bytes);
      return "web-" + Array.from(bytes, (b) => String(b % 10)).join("");
    }

    let phone = localStorage.getItem("angad_ai_chat_phone");
    if (!phone || !phone.startsWith("web-")) {
      phone = newPhone();
      localStorage.setItem("angad_ai_chat_phone", phone);
    }

    let shown = 0;        // history items already on screen
    let currentStep = "INITIAL_CONTACT";
    let pollTimer = null;
    let polling = null;   // the background check in flight, if any
    let lastPending = null; // latest automatic message already accounted for
    // Steps where something can happen without the client typing: the web form is submitted in
    // another tab, the proposal agent finishes a draft or a revision, or a follow-up reminder
    // goes out (or the conversation is archived) while we wait on the client.
    const WATCH_STEPS = ["AWAITING_INTAKE", "DRAFTING", "REVISING", "PROPOSAL_SENT", "AWAITING_SCOPE_CONFIRM"];
    const POLL_MS = 5000;

    function escapeHtml(s) {
      return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }

    function linkify(text) {
      const safe = escapeHtml(text);
      return safe.replace(/(https?:\/\/[^\s<]+)/g, (url) => {
        const clean = url.replace(/[.,!?)]+$/, "");
        const trail = url.slice(clean.length);
        return `<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>${trail}`;
      });
    }

    function appendBubble(role, text, metaText) {
      const div = document.createElement("div");
      div.className = "msg " + role;
      div.innerHTML = role === "agent" ? linkify(text) : escapeHtml(text);
      if (metaText) {
        const m = document.createElement("div");
        m.className = "meta";
        m.textContent = metaText;
        div.appendChild(m);
      }
      messagesEl.appendChild(div);
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function renderChips(step, buttons) {
      const sampleIntake = [
        "Business description: 3-location family dental clinic in Toronto",
        "Workflows: booking appointments and answering patient questions on WhatsApp",
        "Pain points: front desk misses calls and retypes insurance forms",
        "Team size: 12",
        "Tools: Gmail, Dentrix, Google Sheets",
        "Specific request: patient data must stay in Canada",
      ].join("\n");
      const presets = {
        INITIAL_CONTACT: ["Hello"],
        AWAITING_INTAKE: DEBUG ? [sampleIntake, "Speak with Angad"] : ["Speak with Angad"],
        DRAFTING: ["Speak with Angad"],
        PROPOSAL_SENT: DEBUG
          ? ["Accept", "Request changes", "Can you also add Slack alerts for new bookings?", "Not interested"]
          : ["Accept", "Request changes", "Not interested"],
        REVISING: ["Speak with Angad", "Not interested"],
        AWAITING_SCOPE_CONFIRM: ["CONFIRM", "Request changes"],
        ACCEPTED: ["Speak with Angad"],
        REJECTED: ["Hello"],
        HANDED_OFF: ["STOP", "START"],
      };
      // The agent's own quick replies (WhatsApp buttons) win over the presets.
      const list = buttons && buttons.length ? buttons.map((b) => b.title) : (presets[step] || ["Hello", "STOP"]);
      chipsEl.innerHTML = "";
      list.forEach((label) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip";
        btn.textContent = label.includes("\n") ? "Send sample business details" : label;
        btn.onclick = () => sendMessage(label);
        chipsEl.appendChild(btn);
      });
    }

    async function sendMessage(text) {
      const trimmed = (text || "").trim();
      if (!trimmed) return;
      sendBtn.disabled = true;  // pauses the background check
      if (polling) await polling.catch(() => {});
      appendBubble("user", trimmed);
      inputEl.value = "";
      try {
        const resp = await fetch("/dev/simulate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ phone, body: trimmed }),
        });
        if (!resp.ok) {
          let detail = "";
          try { detail = (await resp.json()).detail; } catch (e) { /* not JSON */ }
          if (resp.status === 429 && typeof detail === "string") {
            appendBubble("sys", detail);
          } else if (DEBUG) {
            appendBubble("sys", "Error " + resp.status + ": " + JSON.stringify(detail));
          } else {
            appendBubble("sys", "Sorry, something went wrong. Please try again in a moment.");
          }
          return;
        }
        const data = await resp.json();
        setStep(data.workflow_step, data.client_type, data.reply_buttons);

        if (data.reply) {
          const meta = DEBUG ? `${data.workflow_step} · ${data.consent_status} · llm=${data.llm_called}` : "";
          appendBubble("agent", data.reply, meta);
        } else if (DEBUG) {
          appendBubble("sys", "(No reply sent — conversation is " + data.consent_status + ")");
        } else if (data.consent_status === "OPTED_OUT") {
          appendBubble("sys", "You have opted out. Send START to chat again.");
        }
        shown += data.reply ? 2 : 1;
        await refreshHistory();
      } catch (err) {
        appendBubble("sys", DEBUG ? "Network error: " + err.message : "Can't reach the assistant right now. Please try again.");
      } finally {
        sendBtn.disabled = false;
        inputEl.focus();
      }
    }

    formEl.addEventListener("submit", (e) => {
      e.preventDefault();
      sendMessage(inputEl.value);
    });

    function setStep(step, clientType, buttons) {
      currentStep = step;
      stepBadge.textContent = DEBUG ? step + (clientType ? " · " + clientType : "") : (STEP_LABELS[step] || "");
      renderChips(step, buttons);
      schedulePoll();
    }

    function renderItem(item) {
      if (item.role === "user") {
        appendBubble("user", item.text);
      } else if (item.role === "proposal") {
        appendBubble("agent", item.text, "Proposal sent automatically");
      } else {
        appendBubble("agent", item.text);
      }
    }

    // Fetch the server's history and draw anything not on screen yet (e.g. the proposal).
    async function refreshHistory(fromPoll) {
      const resp = await fetch("/dev/chat-history", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone }),
      });
      if (!resp.ok) return null;
      const data = await resp.json();
      const fresh = data.items.slice(shown);
      fresh.forEach(renderItem);
      shown = Math.max(shown, data.items.length);
      // An automatic message with nothing new in the chat: e.g. the form was just submitted.
      if (fromPoll && fresh.length === 0 && data.pending_prompt && data.pending_prompt !== lastPending) {
        appendBubble("agent", data.pending_prompt, "Sent automatically");
      }
      lastPending = data.pending_prompt;
      if (data.workflow_step !== currentStep) setStep(data.workflow_step);
      return data;
    }

    // While the proposal is being prepared, check every few seconds so it shows up by itself.
    function schedulePoll() {
      clearTimeout(pollTimer);
      if (!WATCH_STEPS.includes(currentStep)) return;
      pollTimer = setTimeout(async () => {
        if (!sendBtn.disabled && !document.hidden) {
          polling = refreshHistory(true);
          try { await polling; } catch (err) { /* try again on the next tick */ }
          polling = null;
        }
        schedulePoll();
      }, POLL_MS);
    }

    resetBtn.addEventListener("click", () => {
      phone = newPhone();
      localStorage.setItem("angad_ai_chat_phone", phone);
      messagesEl.innerHTML = "";
      shown = 0;
      appendBubble("sys", "New chat started. Say Hello to begin.");
      setStep("INITIAL_CONTACT");
      inputEl.focus();
    });

    (async () => {
      renderChips("INITIAL_CONTACT");
      try {
        const data = await refreshHistory();
        if (!data || data.items.length === 0) {
          appendBubble("sys", DEBUG
            ? "Connected to live Angad AI Services backend. Type 'Hello' or click a quick reply below."
            : "Hi! I'm Angad's assistant. Say Hello to start, and you'll get a tailored AI proposal within 30 minutes.");
        } else {
          appendBubble("sys", "Earlier messages restored. Click New Chat to start over.");
          setStep(data.workflow_step);
        }
      } catch (err) {
        appendBubble("sys", DEBUG ? "Network error: " + err.message : "Can't reach the assistant right now. Please refresh in a moment.");
      }
    })();
  </script>
</body>
</html>
"""


@router.get("/", response_class=HTMLResponse)
@router.get("/chat", response_class=HTMLResponse)
def live_chat_ui() -> HTMLResponse:
    """Real-time mobile & desktop Web Chat UI backed by the exact same intake pipeline."""
    settings = get_settings()
    digits = re.sub(r"\D", "", settings.whatsapp_display_number or "")
    link = (
        f'<a class="wa-btn" href="https://wa.me/{digits}?text=Hello" target="_blank" '
        f'rel="noopener noreferrer">WhatsApp</a>'
        if digits
        else ""
    )
    portfolio = settings.portfolio_url.strip()
    portfolio_link = (
        f'<a href="{html.escape(portfolio, quote=True)}" target="_blank" rel="noopener noreferrer">See our work</a>'
        if portfolio.startswith(("https://", "http://"))
        else ""
    )
    page = (
        _CHAT_HTML.replace("<!--WHATSAPP_LINK-->", link)
        .replace("<!--PORTFOLIO_LINK-->", portfolio_link)
        .replace("/*CHAT_DEBUG*/false", "true" if settings.chat_debug else "false")
    )
    return HTMLResponse(content=page)

_BASE_STYLE = """
<style>
  :root { color-scheme: light; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #f6f7fb; color: #161922; margin: 0; padding: 16px; line-height: 1.5; }
  .card { max-width: 680px; margin: 0 auto; background: #fff; border-radius: 14px;
          padding: 24px; box-shadow: 0 4px 20px rgba(15,23,42,0.06); }
  h1 { font-size: 1.4rem; margin: 0 0 6px; }
  h2 { font-size: 1.1rem; margin: 22px 0 10px; border-bottom: 1px solid #e5e7eb; padding-bottom: 6px; }
  .sub { color: #4b5563; font-size: 0.92rem; margin: 0 0 18px; }
  label { display: block; font-weight: 600; font-size: 0.9rem; margin: 14px 0 6px; }
  input[type=text], input[type=number], select, textarea {
    width: 100%; box-sizing: border-box; padding: 10px 12px; border: 1px solid #d1d5db;
    border-radius: 8px; font-size: 0.95rem; background: #fff; }
  textarea { min-height: 82px; resize: vertical; }
  .checks { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }
  .checks label { font-weight: 400; margin: 0; display: flex; align-items: center; gap: 6px;
                  padding: 6px 8px; border: 1px solid #e5e7eb; border-radius: 8px; }
  button { margin-top: 20px; width: 100%; padding: 12px 16px; border: 0; border-radius: 10px;
           background: #111827; color: #fff; font-weight: 600; font-size: 1rem; cursor: pointer; }
  button:hover { background: #1f2937; }
  .grid3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin: 16px 0; }
  .metric { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; }
  .metric .k { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; }
  .metric .v { font-size: 1.25rem; font-weight: 700; margin-top: 4px; color: #0f172a; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 0.9rem; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid #e5e7eb; }
  td.num, th.num { text-align: right; white-space: nowrap; }
  .pill { display: inline-block; background: #eef2ff; color: #3730a3; padding: 3px 10px;
          border-radius: 999px; font-size: 0.8rem; font-weight: 600; }
  .opt { color: #6b7280; font-weight: 400; }
  .error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b;
           padding: 12px; border-radius: 10px; margin: 10px 0; }
  .notice { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46;
            padding: 14px; border-radius: 10px; margin-top: 14px; }
</style>
"""


def _page(title: str, body_html: str) -> HTMLResponse:
    doc = (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'/>"
        f"<title>{html.escape(title)}</title>{_BASE_STYLE}</head>"
        f"<body><div class='card'>{body_html}</div></body></html>"
    )
    return HTMLResponse(content=doc)


_FORM_STEPS = frozenset({"INITIAL_CONTACT", "AWAITING_INTAKE"})
_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "knowledge_base" / "intake_template.xlsx"
_TEXTAREA_FIELDS = frozenset({"business_description", "workflows", "pain_points", "specific_requests"})
_REQUIRED_FORM_FIELDS = frozenset(REQUIRED_INTAKE_FIELDS)
_PLACEHOLDERS: dict[str, str] = {
    "business_name": "Maple Dental Clinic",
    "business_description": "e.g. A 3-location dental clinic in Toronto serving families",
    "workflows": "e.g. Booking appointments, answering patient questions, insurance paperwork",
    "pain_points": "e.g. Front desk misses calls; staff retype insurance forms by hand",
    "team_size": "12",
    "systems_used": "e.g. Gmail, Dentrix, Google Sheets, WhatsApp",
    "monthly_volume": "e.g. 1,500 patient messages and 300 insurance forms a month",
    "compliance": "e.g. Patient data must stay in Canada",
    "timeline": "e.g. Live within 6 weeks",
    "budget": "e.g. $5k-$10k to start",
    "specific_requests": "One per line, e.g.\nWhatsApp booking assistant\nMust work with Dentrix",
}


def _lookup_conversation_by_token(db: Session, token: str) -> Conversation:
    conv = db.scalar(select(Conversation).where(Conversation.form_token == token))
    if conv is None:
        raise HTTPException(status_code=404, detail="Intake form link is invalid or expired.")
    return conv


async def _parse_submission_body(request: Request) -> tuple[dict[str, Any], bool]:
    """Support both HTML form POSTs and JSON POSTs (for API/test/CLI usage)."""
    content_type = (request.headers.get("content-type") or "").lower()
    wants_json = "application/json" in content_type or "application/json" in (
        request.headers.get("accept") or ""
    ).lower()
    if "application/json" in content_type:
        data = dict(await request.json())
        for key in ("systems_used", "specific_requests"):
            if isinstance(data.get(key), list):  # accept lists from API callers
                sep = ", " if key == "systems_used" else "\n"
                data[key] = sep.join(str(v) for v in data[key])
        return data, True
    form = await request.form()
    return {key: str(form.get(key) or "").strip() for key in form.keys()}, wants_json


def _form_field(name: str, label: str, value: str = "") -> str:
    required = name in _REQUIRED_FORM_FIELDS
    attrs = f"id='{name}' name='{name}'" + (" required" if required else "")
    placeholder = html.escape(_PLACEHOLDERS.get(name, ""), quote=True)
    marker = "" if required else " <span class='opt'>(optional)</span>"
    if name in _TEXTAREA_FIELDS:
        control = f"<textarea {attrs} placeholder='{placeholder}'>{html.escape(value)}</textarea>"
    else:
        kind = "number' min='1" if name == "team_size" else "text"
        control = f"<input type='{kind}' {attrs} placeholder='{placeholder}' value='{html.escape(value, quote=True)}'/>"
    return f"<label for='{name}'>{html.escape(label)}{marker}</label>{control}"


def _intake_form_page(token: str, values: Optional[dict[str, Any]] = None, error: str = "") -> HTMLResponse:
    values = values or {}
    fields = [(name, label) for name, label in FIELD_LABELS.items()]
    fields.append(("specific_requests", "Anything specific you need?"))
    inputs = "".join(_form_field(name, label, str(values.get(name, "") or "")) for name, label in fields)
    error_html = f"<div class='error'>{html.escape(error)}</div>" if error else ""
    body = f"""
    <span class='pill'>Angad AI Services</span>
    <h1>Tell us about your business</h1>
    <p class='sub'>About 5 minutes. You'll get a tailored AI proposal in your chat within 30 minutes,
    and every specific request you list here will be answered in it.</p>
    {error_html}
    <form method='post' action='/intake/{html.escape(token)}'>
      {inputs}
      <button type='submit'>Send my details</button>
    </form>
    """
    return _page("Angad AI Services — Business Intake", body)


def _already_received_page() -> HTMLResponse:
    body = """
    <span class='pill'>Angad AI Services</span>
    <h1>We already have your details</h1>
    <p class='sub'>Your proposal is on its way. Check the chat where you started, and reply there with anything you'd like to add.</p>
    """
    return _page("Angad AI Services — Details Received", body)


@router.get("/intake/{token}", response_class=HTMLResponse)
def get_intake_form(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    conv = _lookup_conversation_by_token(db, token)
    if conv.workflow_step not in _FORM_STEPS:
        return _already_received_page()
    return _intake_form_page(token)


@router.post("/intake/{token}")
async def submit_intake_form(token: str, request: Request, db: Session = Depends(get_db)):
    conv = _lookup_conversation_by_token(db, token)
    raw, wants_json = await _parse_submission_body(request)
    if conv.workflow_step not in _FORM_STEPS:
        if wants_json:
            return JSONResponse({"status": "already_received", "workflow_step": conv.workflow_step}, status_code=409)
        return _already_received_page()
    try:
        validated = IntakeFormInput.model_validate(raw)
    except ValidationError as exc:
        if wants_json:
            raise HTTPException(status_code=422, detail=exc.errors(include_url=False, include_context=False)) from exc
        missing = sorted({FIELD_LABELS.get(str(err["loc"][0]), str(err["loc"][0])) for err in exc.errors()})
        return _intake_form_page(token, raw, "Please complete: " + "; ".join(missing))

    settings = get_settings()
    reply = apply_intake(
        db,
        conv,
        extracted=extracted_from_form(validated),
        source="form",
        request_source="form",
        settings=settings,
    )
    proactive_sent = send_proactive_sms(db, conv, reply, settings=settings)

    if wants_json:
        return JSONResponse(
            {
                "status": "submitted",
                "workflow_step": conv.workflow_step,
                "proactive_sms_sent": proactive_sent,
                "reply_preview": reply,
            }
        )
    note = (
        "We've sent a confirmation to your chat."
        if proactive_sent
        else "Go back to the chat where you started; the confirmation appears there in a few seconds."
    )
    body = f"""
    <span class='pill'>Details received</span>
    <h1>Thank you!</h1>
    <p class='sub'>Your tailored AI proposal will arrive in your chat within 30 minutes.</p>
    <div class='notice'>{note}</div>
    """
    return _page("Details Received — Angad AI Services", body)


@router.get("/req/{segment}/{token}")
def legacy_form_link(segment: str, token: str) -> RedirectResponse:
    """Links sent by the earlier flow open the new intake form."""
    return RedirectResponse(url=f"/intake/{token}", status_code=307)


@router.get("/static/intake-template.xlsx")
def intake_template() -> FileResponse:
    return FileResponse(
        _TEMPLATE_PATH,
        media_type=XLSX_MIME,
        filename="Angad-AI-Services-intake-template.xlsx",
    )


def _published_proposal(db: Session, token: str) -> Proposal:
    proposal = db.scalar(select(Proposal).where(Proposal.token == token))
    if proposal is None or proposal.status in ("READY", "DISCARDED"):
        raise HTTPException(status_code=404, detail="Proposal not found.")
    return proposal


def _proposal_notice(db: Session, proposal: Proposal) -> str:
    """A note at the top of a version that is no longer the one on offer (escaped HTML)."""
    if proposal.status == "SUPERSEDED":
        newest = db.scalar(
            select(Proposal)
            .where(Proposal.conversation_id == proposal.conversation_id, Proposal.status.in_(("SENT", "ACCEPTED", "REJECTED")))
            .order_by(Proposal.version.desc())
        )
        if newest is not None:
            link = html.escape(build_proposal_url(newest), quote=True)
            return (
                f"This is version {proposal.version}. It was replaced by version {newest.version}: "
                f"<a href='{link}'>see the latest version</a>."
            )
        return f"This is version {proposal.version}. It was replaced by a newer version."
    if proposal.status == "ACCEPTED":
        acceptance = db.scalar(select(Acceptance).where(Acceptance.proposal_id == proposal.id))
        when = f" on {acceptance.confirmed_at:%B %d, %Y}" if acceptance else ""
        return f"Phase 1 of this version was confirmed{html.escape(when)}. Angad will send the contract."
    if proposal.status == "REJECTED":
        return "This request was closed. Message us anytime to start a new one."
    return ""


# The .pdf route must be registered before /proposal/{token}, which would also match "x.pdf".
@router.get("/proposal/{token}.pdf")
def get_proposal_pdf(token: str, db: Session = Depends(get_db)) -> Response:
    proposal = _published_proposal(db, token)
    try:
        pdf = render_proposal_pdf(proposal, notice_html=_proposal_notice(db, proposal))
    except PdfUnavailable:
        raise HTTPException(status_code=503, detail="PDF is temporarily unavailable; open the web version instead.")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{pdf_filename(proposal)}"',
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex",
        },
    )


@router.get("/proposal/{token}", response_class=HTMLResponse)
def get_proposal_page(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    proposal = _published_proposal(db, token)
    return HTMLResponse(
        content=render_proposal_html(proposal, notice_html=_proposal_notice(db, proposal)),
        headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"},
    )


def _quote_to_detail(quote: Quote) -> QuoteDetailResponse:
    heading = (
        "Additional use cases proposed"
        if quote.client_type == "individual"
        else "Additional use cases to explore"
    )
    return QuoteDetailResponse(
        quote_ref=quote.quote_ref,
        token=quote.token,
        client_type=quote.client_type,  # type: ignore[arg-type]
        selected_use_cases=list(quote.selected_use_cases or []),
        additional_use_cases=list(quote.additional_use_cases or []),
        additional_use_cases_heading=heading,
        sizing_params=dict(quote.sizing_params or {}),
        tech_stack_breakdown=list(quote.tech_stack_breakdown or []),
        service_fee_breakdown=list(quote.service_fee_breakdown or []),
        monthly_tech_low_usd=quote.monthly_tech_low_usd,
        monthly_tech_high_usd=quote.monthly_tech_high_usd,
        monthly_tech_est_usd=quote.monthly_tech_est_usd,
        onetime_build_usd=quote.onetime_build_usd,
        monthly_retainer_usd=quote.monthly_retainer_usd,
        created_at=quote.created_at.isoformat(),
    )


@router.get("/quote/{token}.json", response_model=QuoteDetailResponse)
def get_quote_json(token: str, db: Session = Depends(get_db)) -> QuoteDetailResponse:
    quote = db.scalar(select(Quote).where(Quote.token == token))
    if quote is None:
        raise HTTPException(status_code=404, detail="Quote not found.")
    return _quote_to_detail(quote)


@router.get("/quote/{token}", response_class=HTMLResponse)
def get_quote_html(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    quote = db.scalar(select(Quote).where(Quote.token == token))
    if quote is None:
        raise HTTPException(status_code=404, detail="Quote not found.")
    detail = _quote_to_detail(quote)

    selected_html = "".join(
        f"<li><strong>{html.escape(uc['name'])}</strong> ({html.escape(uc.get('complexity', 'medium'))}) — "
        f"{html.escape(uc.get('summary', ''))}</li>"
        for uc in detail.selected_use_cases
    )
    additional_html = "".join(
        f"<li><strong>{html.escape(uc['name'])}</strong> — {html.escape(uc.get('summary', ''))}</li>"
        for uc in detail.additional_use_cases
    )
    tech_rows = "".join(
        f"<tr><td>{html.escape(li['item'])}<br/><small style='color:#6b7280'>{html.escape(li['detail'])}</small></td>"
        f"<td class='num'>${int(li['amount_usd']):,}/mo</td></tr>"
        for li in detail.tech_stack_breakdown
    )
    fee_rows = "".join(
        f"<tr><td>{html.escape(li['item'])}<br/><small style='color:#6b7280'>{html.escape(li['detail'])}</small></td>"
        f"<td class='num'>${int(li['amount_usd']):,}</td></tr>"
        for li in detail.service_fee_breakdown
    )

    body = f"""
    <span class='pill'>Angad AI Services · {html.escape(detail.client_type.title())} Proposal · {html.escape(detail.quote_ref)}</span>
    <h1>AI Enablement Estimate</h1>
    <p class='sub'>Deterministic cost breakdown based on your submitted requirements and sizing parameters.</p>

    <div class='grid3'>
      <div class='metric'>
        <div class='k'>Est. Monthly Tech Stack</div>
        <div class='v'>${detail.monthly_tech_low_usd:,} - ${detail.monthly_tech_high_usd:,}/mo</div>
      </div>
      <div class='metric'>
        <div class='k'>One-Time Build &amp; Enablement</div>
        <div class='v'>${detail.onetime_build_usd:,}</div>
      </div>
      <div class='metric'>
        <div class='k'>Optional Monthly Retainer</div>
        <div class='v'>${detail.monthly_retainer_usd:,}/mo</div>
      </div>
    </div>

    <h2>Selected Use Cases</h2>
    <ul>{selected_html}</ul>

    <h2>Estimated Monthly Tech Stack Breakdown</h2>
    <table>
      <thead><tr><th>Component</th><th class='num'>Est. Monthly</th></tr></thead>
      <tbody>{tech_rows}
        <tr><td><strong>Estimated Monthly Total</strong></td><td class='num'><strong>${detail.monthly_tech_est_usd:,}/mo</strong></td></tr>
      </tbody>
    </table>

    <h2>Angad AI Services — Build &amp; Enablement Fees</h2>
    <table>
      <thead><tr><th>Deliverable</th><th class='num'>One-Time USD</th></tr></thead>
      <tbody>{fee_rows}
        <tr><td><strong>Total One-Time Build</strong></td><td class='num'><strong>${detail.onetime_build_usd:,}</strong></td></tr>
      </tbody>
    </table>

    <h2>{html.escape(detail.additional_use_cases_heading)}</h2>
    <ul>{additional_html}</ul>

    <p class='sub' style='margin-top:20px'>
      JSON API: <a href='/quote/{html.escape(token)}.json'>/quote/{html.escape(token)}.json</a> ·
      Reply <strong>HUMAN</strong> in your chat anytime to speak directly with Angad.
    </p>
    """
    return _page(f"Quote {detail.quote_ref} — Angad AI Services", body)

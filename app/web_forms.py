"""Mobile-friendly HTML web forms (/req/individual/{token}, /req/org/{token}) & Quote views (/quote/{token})."""

from __future__ import annotations

import html
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import Conversation, Quote, get_db
from app.engine import handle_form_submission
from app.ingest import send_proactive_sms
from app.rules import get_logger
from app.schemas import IndividualRequirementsInput, OrgRequirementsInput, QuoteDetailResponse

logger = get_logger("angad_ai.web")
router = APIRouter(tags=["web-forms"])

_CHAT_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>Angad AI Services — Live Intake &amp; Quoting Agent</title>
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
  </style>
</head>
<body>
  <div class="shell">
    <header>
      <div>
        <h1>Angad AI Services</h1>
        <div class="sub">Live AI Enablement Intake, RAG Discovery &amp; Deterministic Quoting</div>
      </div>
      <div class="hdr-right">
        <span id="stepBadge" class="badge">INITIAL_CONTACT</span>
        <!--WHATSAPP_LINK-->
        <button id="resetBtn" class="reset-btn" type="button">New Chat</button>
      </div>
    </header>

    <div id="messages"></div>

    <div id="chips" class="chips"></div>

    <form id="composer" class="composer" autocomplete="off">
      <input id="msgInput" type="text" placeholder="Type a message (start with Hello)..." required/>
      <button id="sendBtn" type="submit">Send</button>
    </form>
  </div>

  <script>
    const messagesEl = document.getElementById("messages");
    const chipsEl = document.getElementById("chips");
    const stepBadge = document.getElementById("stepBadge");
    const formEl = document.getElementById("composer");
    const inputEl = document.getElementById("msgInput");
    const sendBtn = document.getElementById("sendBtn");
    const resetBtn = document.getElementById("resetBtn");

    function newPhone() {
      const rand = Math.floor(1000000 + Math.random() * 8999999);
      return "+1416" + rand;
    }

    let phone = localStorage.getItem("angad_ai_chat_phone");
    if (!phone) {
      phone = newPhone();
      localStorage.setItem("angad_ai_chat_phone", phone);
    }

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

    function renderChips(step) {
      const presets = {
        INITIAL_CONTACT: ["Hello"],
        CLASSIFYING: ["Individual, 3 users", "Organization, 50 users", "Speak with Angad"],
        AWAITING_REQ_FORM: ["DONE", "Remind me of the form link"],
        USE_CASE_SELECTION: ["1, 2", "ALL", "Speak with Angad"],
        CLARIFYING: ["3000 messages/mo, 2 integrations, cloud hosting, 30 days", "25000/mo, 4 integrations, private LLM + Canada residency, 60 days"],
        QUOTED: ["Speak with Angad", "STOP"],
        HANDED_OFF: ["STOP", "START"],
      };
      const list = presets[step] || ["Hello", "DONE", "STOP"];
      chipsEl.innerHTML = "";
      list.forEach((label) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip";
        btn.textContent = label;
        btn.onclick = () => sendMessage(label);
        chipsEl.appendChild(btn);
      });
    }

    async function sendMessage(text) {
      const trimmed = (text || "").trim();
      if (!trimmed) return;
      appendBubble("user", trimmed);
      inputEl.value = "";
      sendBtn.disabled = true;
      try {
        const resp = await fetch("/dev/simulate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ phone, body: trimmed }),
        });
        if (!resp.ok) {
          appendBubble("sys", "Error " + resp.status + ": " + (await resp.text()));
          return;
        }
        const data = await resp.json();
        stepBadge.textContent = data.workflow_step + (data.client_type ? " · " + data.client_type : "");
        renderChips(data.workflow_step);

        if (data.reply) {
          const meta = `${data.workflow_step} · ${data.consent_status} · llm=${data.llm_called}`;
          appendBubble("agent", data.reply, meta);
        } else {
          appendBubble("sys", "(No reply sent — conversation is " + data.consent_status + ")");
        }
      } catch (err) {
        appendBubble("sys", "Network error: " + err.message);
      } finally {
        sendBtn.disabled = false;
        inputEl.focus();
      }
    }

    formEl.addEventListener("submit", (e) => {
      e.preventDefault();
      sendMessage(inputEl.value);
    });

    resetBtn.addEventListener("click", () => {
      phone = newPhone();
      localStorage.setItem("angad_ai_chat_phone", phone);
      messagesEl.innerHTML = "";
      stepBadge.textContent = "INITIAL_CONTACT";
      appendBubble("sys", "Started a fresh chat session. Send 'Hello' to begin.");
      renderChips("INITIAL_CONTACT");
      inputEl.focus();
    });

    appendBubble("sys", "Connected to live Angad AI Services backend. Type 'Hello' or click a quick reply below.");
    renderChips("INITIAL_CONTACT");
  </script>
</body>
</html>
"""


@router.get("/", response_class=HTMLResponse)
@router.get("/chat", response_class=HTMLResponse)
def live_chat_ui() -> HTMLResponse:
    """Real-time mobile & desktop Web Chat UI backed by the exact same intake pipeline."""
    digits = re.sub(r"\D", "", get_settings().whatsapp_display_number or "")
    link = (
        f'<a class="wa-btn" href="https://wa.me/{digits}?text=Hello" target="_blank" '
        f'rel="noopener noreferrer">WhatsApp</a>'
        if digits
        else ""
    )
    return HTMLResponse(content=_CHAT_HTML.replace("<!--WHATSAPP_LINK-->", link))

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


def _form_reply_instructions(prompt: str, queued: bool) -> str:
    if queued:
        return (
            f"Your {prompt} is queued for delivery. "
            "If it doesn't arrive, reply DONE in the conversation where you started to receive it."
        )
    return f"Reply DONE in the conversation where you started to receive your {prompt}."


def _lookup_conversation_by_form_token(db: Session, token: str, expected_type: str) -> Conversation:
    conv = db.scalar(select(Conversation).where(Conversation.form_token == token))
    if conv is None or (conv.client_type and conv.client_type != expected_type):
        raise HTTPException(status_code=404, detail="Intake form link is invalid or expired.")
    return conv


async def _parse_submission_body(request: Request) -> tuple[dict[str, Any], bool]:
    """Support both HTML form POSTs and JSON POSTs (for API/test/CLI usage)."""
    content_type = (request.headers.get("content-type") or "").lower()
    wants_json = "application/json" in content_type or "application/json" in (
        request.headers.get("accept") or ""
    ).lower()

    if "application/json" in content_type:
        data = await request.json()
        return dict(data), True

    form = await request.form()
    parsed: dict[str, Any] = {}
    multi_fields = {"daily_tools", "target_departments", "compliance_needs"}
    for key in form.keys():
        if key in multi_fields:
            parsed[key] = [str(v) for v in form.getlist(key) if str(v).strip()]
        else:
            parsed[key] = str(form.get(key) or "").strip()
    return parsed, wants_json


@router.get("/req/individual/{token}", response_class=HTMLResponse)
def get_individual_form(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    _lookup_conversation_by_form_token(db, token, "individual")
    tools = ["Gmail", "Google Drive", "Notion", "Slack", "CRM (HubSpot/Pipedrive)", "PDFs & Docs", "Spreadsheets", "Calendar"]
    tool_checks = "".join(
        f"<label><input type='checkbox' name='daily_tools' value='{html.escape(t)}'/> {html.escape(t)}</label>"
        for t in tools
    )
    body = f"""
    <span class='pill'>Angad AI Services · Individual / Small Team (&le;10 Users)</span>
    <h1>AI Enablement Requirements</h1>
    <p class='sub'>Takes ~2 minutes. We'll match tailored AI use cases and send your itemized quote in your chat.</p>
    <form method='post' action='/req/individual/{html.escape(token)}'>
      <label for='name'>Your Name</label>
      <input id='name' name='name' type='text' required placeholder='Alex Rivera'/>

      <label for='role'>Your Role</label>
      <input id='role' name='role' type='text' required placeholder='Founder, Consultant, Operations Lead'/>

      <label for='team_size'>Team Size (1-10)</label>
      <input id='team_size' name='team_size' type='number' min='1' max='10' value='1' required/>

      <label for='bottlenecks'>Top 2-3 Repetitive Bottlenecks</label>
      <textarea id='bottlenecks' name='bottlenecks' required placeholder='e.g. Triaging inbound emails, pulling data from PDF invoices, following up with leads'></textarea>

      <label>Current Daily Tools &amp; Data Sources</label>
      <div class='checks'>{tool_checks}</div>

      <label for='other_tools'>Other Tools (optional)</label>
      <input id='other_tools' name='other_tools' type='text' placeholder='e.g. Stripe, Airtable, WhatsApp'/>

      <label for='goal_30_day'>30-Day Goal</label>
      <textarea id='goal_30_day' name='goal_30_day' required placeholder='What does a clear win look like 30 days from now?'></textarea>

      <label for='monthly_volume'>Estimated Monthly Volume (messages / docs / queries)</label>
      <input id='monthly_volume' name='monthly_volume' type='text' value='2000' required placeholder='e.g. 2000'/>

      <label for='timeline'>Target Timeline</label>
      <input id='timeline' name='timeline' type='text' value='30 days' required placeholder='e.g. 2-4 weeks'/>

      <label for='budget_band'>Target Budget Band (USD)</label>
      <select id='budget_band' name='budget_band'>
        <option value='$2k-$5k'>$2,000 - $5,000</option>
        <option value='$5k-$10k'>$5,000 - $10,000</option>
        <option value='$10k+'>$10,000+</option>
      </select>

      <button type='submit'>Submit Requirements</button>
    </form>
    """
    return _page("Angad AI Services — Individual Intake", body)


@router.post("/req/individual/{token}")
async def submit_individual_form(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    conv = _lookup_conversation_by_form_token(db, token, "individual")
    raw, wants_json = await _parse_submission_body(request)
    try:
        validated = IndividualRequirementsInput.model_validate(raw)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    settings = get_settings()
    submission, next_sms = handle_form_submission(
        db=db,
        conversation=conv,
        client_type="individual",
        payload=validated.model_dump(),
        settings=settings,
    )
    proactive_sent = send_proactive_sms(db, conv, next_sms, settings=settings)
    instructions = _form_reply_instructions("sizing question", proactive_sent)

    if wants_json:
        return JSONResponse(
            {
                "status": "submitted",
                "submission_id": str(submission.id),
                "workflow_step": conv.workflow_step,
                "proactive_sms_sent": proactive_sent,
                "reply_instructions": instructions,
                "next_sms_preview": next_sms,
                "selected_use_case_ids": conv.collected_fields.get("selected_use_case_ids", []),
            }
        )

    body = f"""
    <span class='pill'>Submission Received</span>
    <h1>Thanks, {html.escape(validated.name)}!</h1>
    <p class='sub'>Angad AI Services analyzed your workflow bottlenecks and prepared your next step.</p>
    <div class='notice'>{instructions}</div>
    """
    return _page("Requirements Submitted — Angad AI Services", body)


@router.get("/req/org/{token}", response_class=HTMLResponse)
def get_org_form(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    _lookup_conversation_by_form_token(db, token, "organization")
    depts = [
        "Sales & Lead Intake",
        "Customer Support",
        "Operations & Finance",
        "Engineering & DevOps",
        "Legal & Compliance",
        "Executive & BI",
    ]
    dept_checks = "".join(
        f"<label><input type='checkbox' name='target_departments' value='{html.escape(d)}'/> {html.escape(d)}</label>"
        for d in depts
    )
    comp_opts = [
        ("canada_residency", "Canadian Data Residency"),
        ("pii_soc2", "PII Redaction / SOC2 Audit"),
        ("private_llm", "Private / VPC LLM"),
    ]
    comp_checks = "".join(
        f"<label><input type='checkbox' name='compliance_needs' value='{val}'/> {label}</label>"
        for val, label in comp_opts
    )
    body = f"""
    <span class='pill'>Angad AI Services · Organization (&gt;10 Users)</span>
    <h1>Organization AI Enablement Intake</h1>
    <p class='sub'>Share your stack, workflows, and compliance needs. We'll shortlist high-ROI AI use cases for your confirmation in your chat.</p>
    <form method='post' action='/req/org/{html.escape(token)}'>
      <label for='company_name'>Company Name</label>
      <input id='company_name' name='company_name' type='text' required placeholder='Northstar Logistics Inc.'/>

      <label for='industry'>Industry</label>
      <input id='industry' name='industry' type='text' required placeholder='Financial Services, Healthcare, SaaS, Logistics'/>

      <label for='total_headcount'>Total Headcount</label>
      <input id='total_headcount' name='total_headcount' type='number' min='11' value='50' required/>

      <label for='expected_ai_users'>Expected AI User Count (&gt;10)</label>
      <input id='expected_ai_users' name='expected_ai_users' type='number' min='11' value='25' required/>

      <label>Target Departments / Workflows</label>
      <div class='checks'>{dept_checks}</div>

      <label for='workflow_notes'>Workflow Details &amp; Pain Points</label>
      <textarea id='workflow_notes' name='workflow_notes' required placeholder='Describe key bottlenecks, manual handoffs, or document/support load'></textarea>

      <label for='existing_tech_stack'>Existing Tech Stack (CRM, ERP, Cloud, DB, Messaging)</label>
      <input id='existing_tech_stack' name='existing_tech_stack' type='text' required placeholder='Salesforce, Postgres, Slack, Zendesk, AWS'/>

      <label>Data &amp; Compliance Needs</label>
      <div class='checks'>{comp_checks}</div>

      <label for='hosting_preference'>LLM Hosting Preference</label>
      <select id='hosting_preference' name='hosting_preference'>
        <option value='cloud'>Standard Cloud LLM APIs (OpenAI / Gemini)</option>
        <option value='private_llm'>Private / Dedicated VPC LLM Hosting</option>
      </select>

      <label for='monthly_volume'>Estimated Monthly Volume (queries / messages / docs)</label>
      <input id='monthly_volume' name='monthly_volume' type='text' value='20000' required/>

      <label for='kb_size'>Knowledge-Base Size</label>
      <select id='kb_size' name='kb_size'>
        <option value='small'>Small (&lt; 500 docs)</option>
        <option value='medium' selected>Medium (500 - 10,000 docs)</option>
        <option value='large'>Large (10,000+ docs)</option>
      </select>

      <label for='kpis_timeline'>Success KPIs &amp; Rollout Timeline</label>
      <textarea id='kpis_timeline' name='kpis_timeline' required placeholder='e.g. Cut ticket response time 50% within 60 days'></textarea>

      <button type='submit'>Submit Organization Intake</button>
    </form>
    """
    return _page("Angad AI Services — Organization Intake", body)


@router.post("/req/org/{token}")
async def submit_org_form(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    conv = _lookup_conversation_by_form_token(db, token, "organization")
    raw, wants_json = await _parse_submission_body(request)
    try:
        validated = OrgRequirementsInput.model_validate(raw)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    settings = get_settings()
    submission, next_sms = handle_form_submission(
        db=db,
        conversation=conv,
        client_type="organization",
        payload=validated.model_dump(),
        settings=settings,
    )
    proactive_sent = send_proactive_sms(db, conv, next_sms, settings=settings)
    instructions = _form_reply_instructions("numbered shortlist of use cases", proactive_sent)

    if wants_json:
        return JSONResponse(
            {
                "status": "submitted",
                "submission_id": str(submission.id),
                "workflow_step": conv.workflow_step,
                "proactive_sms_sent": proactive_sent,
                "reply_instructions": instructions,
                "next_sms_preview": next_sms,
                "selected_use_case_ids": conv.collected_fields.get("selected_use_case_ids", []),
            }
        )

    body = f"""
    <span class='pill'>Organization Intake Received</span>
    <h1>Thanks, {html.escape(validated.company_name)}!</h1>
    <p class='sub'>We matched your stack and priorities against our AI Enablement catalog.</p>
    <div class='notice'>{instructions}</div>
    """
    return _page("Organization Intake Submitted — Angad AI Services", body)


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

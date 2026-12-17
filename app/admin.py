"""Read-only admin view: every proposal the agent made, and where each conversation stands.

GET /admin/proposals, behind HTTP Basic auth (any user name, ADMIN_API_KEY as the password).
Returns 404 while ADMIN_API_KEY is empty, so the page does not exist until it is configured.
Shows masked phone numbers only. Add ?format=json for the same data as JSON.
"""

from __future__ import annotations

import html
import hmac
import statistics
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import Acceptance, Conversation, Proposal, ensure_utc, get_db
from app.proposal_agent import PROPOSAL_TARGET_MIN

router = APIRouter()
_basic = HTTPBasic(auto_error=False, realm="Angad AI admin")
MAX_ROWS = 200

# Funnel order for the step counts.
STEP_ORDER = (
    "INITIAL_CONTACT", "AWAITING_INTAKE", "DRAFTING", "PROPOSAL_SENT", "REVISING",
    "AWAITING_SCOPE_CONFIRM", "ACCEPTED", "REJECTED", "ARCHIVED", "HANDED_OFF",
)


def require_admin(credentials: Optional[HTTPBasicCredentials] = Depends(_basic)) -> None:
    key = get_settings().admin_api_key
    if not key:
        raise HTTPException(status_code=404, detail="Not Found")
    if credentials is None or not hmac.compare_digest(credentials.password.encode(), key.encode()):
        raise HTTPException(
            status_code=401,
            detail="Admin password required.",
            headers={"WWW-Authenticate": 'Basic realm="Angad AI admin"'},
        )


def _money(value: Any) -> str:
    try:
        return f"${int(value):,}"
    except (TypeError, ValueError):
        return "-"


def _when(value: Any) -> str:
    return ensure_utc(value).strftime("%Y-%m-%d %H:%M") if value else "-"


def _rows(db: Session) -> list[dict[str, Any]]:
    accepted = {a.proposal_id: a for a in db.scalars(select(Acceptance))}
    query = (
        select(Proposal, Conversation)
        .join(Conversation, Conversation.id == Proposal.conversation_id)
        .order_by(Proposal.created_at.desc())
        .limit(MAX_ROWS)
    )
    base = get_settings().effective_public_base_url
    rows = []
    for proposal, conv in db.execute(query).all():
        pricing = proposal.pricing or {}
        lock = accepted.get(proposal.id)
        rows.append({
            "ref": proposal.ref,
            "version": proposal.version,
            "status": proposal.status,
            "business": proposal.business_name,
            "client": conv.phone_masked,
            "client_type": pricing.get("client_type") or conv.client_type or "",
            "step": conv.workflow_step,
            "requests": len(proposal.requests or []),
            "phase1_build_usd": pricing.get("phase1_build_usd"),
            "monthly_low_usd": pricing.get("monthly_low_usd"),
            "monthly_high_usd": pricing.get("monthly_high_usd"),
            "minutes_to_send": (proposal.audit or {}).get("minutes_to_send"),
            "created_at": _when(proposal.created_at),
            "sent_at": _when(proposal.sent_at),
            "confirmed_at": _when(lock.confirmed_at) if lock else "",
            "url": f"{base}/proposal/{proposal.token}" if proposal.sent_at else "",
        })
    return rows


def _summary(db: Session, rows: list[dict[str, Any]]) -> dict[str, Any]:
    steps = dict(db.execute(select(Conversation.workflow_step, func.count()).group_by(Conversation.workflow_step)).all())
    timed = [r["minutes_to_send"] for r in rows if r["version"] == 1 and isinstance(r["minutes_to_send"], (int, float))]
    return {
        "conversations_by_step": {s: steps.get(s, 0) for s in STEP_ORDER if steps.get(s)} | {
            s: n for s, n in steps.items() if s not in STEP_ORDER
        },
        "first_proposals_timed": len(timed),
        "median_minutes_to_send": round(statistics.median(timed), 1) if timed else None,
        "late_first_proposals": sum(1 for m in timed if m > PROPOSAL_TARGET_MIN),
        "target_minutes": PROPOSAL_TARGET_MIN,
    }


_STYLE = """<style>
body { font: 14px/1.45 system-ui, -apple-system, sans-serif; margin: 24px; color: #0f172a; background: #f8fafc; }
h1 { font-size: 20px; margin: 0 0 4px; } .muted { color: #64748b; }
.tiles { display: flex; flex-wrap: wrap; gap: 10px; margin: 16px 0; }
.tile { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 10px 14px; min-width: 110px; }
.tile b { display: block; font-size: 20px; } .tile span { color: #64748b; font-size: 12px; }
table { border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #e2e8f0; }
th, td { padding: 7px 9px; border-bottom: 1px solid #e2e8f0; text-align: left; white-space: nowrap; }
th { background: #f1f5f9; font-size: 12px; text-transform: uppercase; color: #475569; }
td.num { text-align: right; font-variant-numeric: tabular-nums; } .late { color: #b91c1c; font-weight: 600; }
.tag { font-size: 11px; padding: 2px 7px; border-radius: 999px; background: #e2e8f0; }
.SENT { background: #dbeafe; } .ACCEPTED { background: #dcfce7; } .REJECTED, .DISCARDED { background: #fee2e2; }
</style>"""


@router.get("/admin/proposals", dependencies=[Depends(require_admin)], include_in_schema=False)
def admin_proposals(request: Request, db: Session = Depends(get_db)):
    rows = _rows(db)
    summary = _summary(db, rows)
    headers = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"}
    if request.query_params.get("format") == "json":
        return JSONResponse({"summary": summary, "proposals": rows}, headers=headers)

    e = html.escape
    tiles = "".join(
        f"<div class='tile'><b>{n}</b><span>{e(step)}</span></div>"
        for step, n in summary["conversations_by_step"].items()
    )
    median = summary["median_minutes_to_send"]
    tiles += (
        f"<div class='tile'><b>{'-' if median is None else f'{median} min'}</b><span>median time to first proposal</span></div>"
        f"<div class='tile'><b>{summary['late_first_proposals']}</b><span>over {PROPOSAL_TARGET_MIN} min</span></div>"
    )
    body = []
    for r in rows:
        minutes = r["minutes_to_send"]
        late = isinstance(minutes, (int, float)) and minutes > PROPOSAL_TARGET_MIN
        link = f"<a href='{e(r['url'])}' target='_blank' rel='noopener'>open</a>" if r["url"] else ""
        monthly = (
            f"{_money(r['monthly_low_usd'])}-{_money(r['monthly_high_usd'])}" if r["monthly_low_usd"] is not None else "-"
        )
        body.append(
            "<tr>"
            f"<td>{e(r['created_at'])}</td><td>{e(r['ref'])} v{r['version']}</td>"
            f"<td><span class='tag {e(r['status'])}'>{e(r['status'])}</span></td>"
            f"<td>{e(r['business'])}</td><td>{e(r['client'])}</td><td>{e(r['client_type'])}</td><td>{e(r['step'])}</td>"
            f"<td class='num'>{r['requests']}</td><td class='num'>{_money(r['phase1_build_usd'])}</td><td class='num'>{monthly}</td>"
            f"<td class='num{' late' if late else ''}'>{'-' if minutes is None else minutes}</td>"
            f"<td>{e(r['sent_at'])}</td><td>{e(r['confirmed_at'])}</td><td>{link}</td>"
            "</tr>"
        )
    table = (
        "<table><thead><tr><th>Created</th><th>Proposal</th><th>Status</th><th>Business</th><th>Client</th>"
        "<th>Type</th><th>Conversation</th><th>Requests</th><th>Phase 1</th><th>Monthly</th><th>Min to send</th>"
        "<th>Sent</th><th>Scope locked</th><th></th></tr></thead><tbody>"
        + ("".join(body) or "<tr><td colspan='14' class='muted'>No proposals yet.</td></tr>")
        + "</tbody></table>"
    )
    page = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'/><meta name='robots' content='noindex'/>"
        f"<title>Proposals - Angad AI admin</title>{_STYLE}</head><body>"
        f"<h1>Proposals</h1><div class='muted'>Latest {MAX_ROWS}, newest first. Times in UTC. "
        "<a href='?format=json'>JSON</a></div>"
        f"<div class='tiles'>{tiles}</div><div style='overflow-x:auto'>{table}</div></body></html>"
    )
    return HTMLResponse(page, headers=headers)

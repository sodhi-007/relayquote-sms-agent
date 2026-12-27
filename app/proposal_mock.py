"""Deterministic stand-ins for the proposal AI steps, used when MOCK_LLM=true (tests, offline demos).

They build a valid draft from the catalog matches and handle three kinds of request so every
path can be exercised offline: infeasible requests, requests that need a Discovery item, and
data-residency requests.
"""

from __future__ import annotations

import re
from typing import Any

from app.schemas import (
    CriticVerdict,
    DevisedUseCase,
    DiscoveryItem,
    ProposalDraft,
    ProposalReplyIntent,
    ProposalSizing,
    RequestCoverage,
    RevisionNote,
)

_INFEASIBLE = ("guarantee", "100%", "replace all", "facial recognition", "fully autonomous", "no human")
_NEEDS_DISCOVERY = ("legacy", "in-house", "custom model", "mainframe", "hardware", "proprietary")
_RESIDENCY = ("canada", "canadian", "on-prem", "stay in", "residency")


def _has(text: str, words: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(w in lowered for w in words)


def _volume(text: str) -> int:
    digits = re.search(r"\d[\d,]*", text or "")
    return int(digits.group().replace(",", "")) if digits else 2000


_STOPWORDS = frozenset(
    "that this with from into your their have must should would could also more than they them when what "
    "which while about every each work works need needs want wants like just some only make sure over".split()
)
# Request wording that points at a component, and how the explanation should describe it.
_HINTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("photo", "scan", "handwrit", "receipt", "image", "picture"), "ocr_api",
     ", reading the photos or scans with text recognition (OCR) and filling in the fields for your review"),
    (("sms", "whatsapp", "text-back", "text back", "missed-call", "missed call", "texts"), "twilio_sms",
     " over SMS and WhatsApp"),
    (("voice", "phone call", "answer calls", "receptionist"), "tts_voice", " with an AI voice that answers the phone"),
)
_LANGUAGE_WORDS = ("french", "english", "spanish", "language", "bilingual", "multilingual")
MAX_MOCK_USE_CASES = 3


def _stems(text: str) -> set[str]:
    words = re.findall(r"[a-z]{4,}", (text or "").lower())
    return {w[:5] for w in words if w not in _STOPWORDS}


def _clip(text: str, limit: int = 300) -> str:
    """Shorten at a word boundary, never mid-word."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def _mentions(text: str, words: tuple[str, ...]) -> bool:
    """Whole-word (prefix) match, so "invoices" does not count as "voice"."""
    return any(re.search(r"\b" + re.escape(w), text, re.IGNORECASE) for w in words)


def _score(request: str, match: dict[str, Any]) -> int:
    about = f"{match.get('name') or ''} {match.get('summary') or ''}"
    score = len(_stems(request) & _stems(about))
    for words, component, _ in _HINTS:
        if _mentions(request, words) and component in (match.get("components") or []):
            score += 2
    return score


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _hint(request: str) -> tuple[list[str], str]:
    components, phrases = [], []
    for words, component, phrase in _HINTS:
        if _mentions(request, words):
            components.append(component)
            phrases.append(phrase)
    if _mentions(request, _LANGUAGE_WORDS):
        phrases.append(", replying in the language each customer writes in")
    return components, phrases[0] if phrases else ""


def mock_devise_proposal(payload: dict[str, Any]) -> ProposalDraft:
    intake = payload.get("client_intake") or {}
    matches = list(payload.get("catalog_matches") or [])
    if not matches:
        matches = [
            {
                "id": None,
                "name": "Workflow Automation Assistant",
                "summary": "",
                "complexity": "medium",
                "components": ["llm_fast", "webhook_integrations"],
            }
        ]
    systems = [str(s) for s in (intake.get("systems_used") or [])]
    requests = [(str(r.get("id")), str(r.get("text") or "")) for r in intake.get("specific_requests") or []]

    # Pick the use cases: the top match first, then the best match for each ordinary request.
    chosen: list[int] = [0]
    best_for: dict[str, int] = {}
    for rid, text in requests:
        if _has(text, _INFEASIBLE) or _has(text, _NEEDS_DISCOVERY) or _has(text, _RESIDENCY):
            continue
        candidates = chosen if len(chosen) >= MAX_MOCK_USE_CASES else range(len(matches))
        # A use case already in the plan wins ties, so requests share use cases where they can.
        best = max(candidates, key=lambda i: (_score(text, matches[i]) + (i in chosen), -i))
        if _score(text, matches[best]) == 0:
            best = 0
        if best not in chosen:
            chosen.append(best)
        best_for[rid] = best
    serving = set(best_for.values()) | {0}
    if len(chosen) == 1 and len(matches) > 1:
        chosen.append(1)  # a later-phase option

    pains = _sentences(str(intake.get("pain_points") or "")) or ["Too much manual, repetitive work."]
    use_cases: list[DevisedUseCase] = []
    ref_of: dict[int, str] = {}
    for n, idx in enumerate(chosen, start=1):
        match = matches[idx]
        ref = f"UC{n}"
        ref_of[idx] = ref
        about = _stems(f"{match.get('name') or ''} {match.get('summary') or ''}")
        pain = max(pains, key=lambda p: (len(_stems(p) & about), -pains.index(p))) if n > 1 else pains[0]
        if n > 1 and not (_stems(pain) & about):
            pain = pains[min(n - 1, len(pains) - 1)]
        own_requests = " ".join(t for r, t in requests if best_for.get(r) == idx).lower()
        summary = str(match.get("summary") or "").strip()
        use_cases.append(
            DevisedUseCase(
                ref=ref,
                catalog_id=match.get("id"),
                name=str(match.get("name") or f"Use case {n}")[:80],
                problem_solved=_clip(pain),
                how_it_works=(summary + " " if summary else "An AI assistant handles the routine steps. ")
                + "Anything unusual goes to your team for review.",
                complexity=match.get("complexity") or "medium",
                components=list(match.get("components") or ["llm_fast"]),
                integrations=(
                    systems[:3] if n == 1 else [s for s in systems if _stems(s) & _stems(own_requests)][:3]
                ) if idx in serving else [],
                phase=1 if idx in serving else 2,
            )
        )

    coverage: list[RequestCoverage] = []
    discovery: list[DiscoveryItem] = []
    flags: list[str] = []
    for rid, text in requests:
        if _has(text, _INFEASIBLE):
            coverage.append(
                RequestCoverage(
                    request_id=rid,
                    status="not_feasible_now",
                    explanation="Current AI cannot do this reliably enough to promise it for a live business.",
                    alternative="Start with AI drafts that your team reviews, then automate more as accuracy is proven.",
                )
            )
            continue
        if _has(text, _NEEDS_DISCOVERY):
            discovery.append(
                DiscoveryItem(
                    title="Connect a custom system",
                    reason="Needs a short technical review before it can be scoped.",
                    request_id=rid,
                )
            )
            coverage.append(
                RequestCoverage(
                    request_id=rid,
                    status="covered_with_constraint",
                    use_case_ref="UC1",
                    explanation="Covered by UC1 once a fixed-fee discovery step confirms how the system can be reached.",
                )
            )
            continue
        if _has(text, _RESIDENCY):
            if "canada_residency" not in flags:
                flags.append("canada_residency")
            coverage.append(
                RequestCoverage(
                    request_id=rid,
                    status="covered_with_constraint",
                    use_case_ref="UC1",
                    explanation="Covered by UC1, hosted and stored in Canadian data centres.",
                )
            )
            continue
        idx = best_for.get(rid, 0)
        uc = use_cases[chosen.index(idx)]
        extra_components, phrase = _hint(text)
        for component in extra_components:
            if component not in uc.components:
                uc.components.append(component)
        coverage.append(
            RequestCoverage(
                request_id=rid,
                status="covered",
                use_case_ref=uc.ref,
                explanation=f"{uc.ref} ({uc.name}) does this in phase {uc.phase}{phrase}.",
            )
        )
    for uc in use_cases:
        uc.addresses_requests = [c.request_id for c in coverage if c.use_case_ref == uc.ref]

    draft = ProposalDraft(
        executive_summary="",
        use_cases=use_cases,
        request_coverage=coverage,
        discovery_items=discovery,
        constraints=["Read access to the systems listed in your intake.", "A staff member to review outputs in the first weeks."],
        assumptions=["Volumes stay close to what you described."],
        sizing=ProposalSizing(
            monthly_volume=_volume(str(intake.get("monthly_volume") or "")),
            compliance_flags=flags,  # type: ignore[arg-type]
        ),
    )
    _finish(draft, str(intake.get("business_name") or "your business"))
    return draft


def _finish(draft: ProposalDraft, business: str) -> None:
    """Summary, deliverables and request links, derived from the use cases and coverage."""
    for uc in draft.use_cases:
        uc.addresses_requests = [c.request_id for c in draft.request_coverage if c.use_case_ref == uc.ref]
    first = [uc.name for uc in draft.use_cases if uc.phase == 1]
    later = [uc.name for uc in draft.use_cases if uc.phase == 2]
    summary = f"A phased plan for {business}. Phase 1 delivers {_join(first)}, covering the requests you listed"
    summary += f"; {_join(later)} can follow once phase 1 is running smoothly." if later else "."
    draft.executive_summary = summary
    draft.phase1_deliverables = [f"{n} running on your real workflow" for n in first][:3] + [
        "Connections to your listed tools, tested end to end",
        "A short handover session and written runbook for your team",
    ]


# ---------------------------------------------------------------------------------------------
# Phase 3: replies to a sent proposal, and revisions
# ---------------------------------------------------------------------------------------------

_ACCEPT_PHRASES = ("go ahead", "let's do it", "lets do it", "sounds good", "we accept", "approved", "deal", "let's proceed")
_REJECT_PHRASES = ("not interested", "no longer interested", "we'll pass", "we will pass", "not for us", "cancel this")
_REMOVE_WORDS = ("remove", "drop", "without", "don't need", "do not need", "no longer need", "skip")
_CHEAPER_WORDS = ("cheaper", "lower", "reduce", "budget", "too expensive", "cost less", "smaller")
_SOONER_WORDS = ("phase 1", "sooner", "first", "right away")
_ADD_WORDS = ("add", "also", "include", "integrate", "connect", "need", "want", "support")
_UNANSWERABLE = ("how long", "when can", "timeline", "start date", "who will", "references")
_CHANGE_VERBS = ("can you add", "could you add", "can we add", "can you remove", "could you remove", "can we remove",
                 "can you make", "could you make", "can we move", "please add", "please remove")

# "Can you also add X?" is a request phrased as a question.
_REQUEST_QUESTION = re.compile(
    r"\b(can|could|would)\s+(you|we)\s+(also\s+|please\s+)?(add|include|remove|drop|make|move|integrate|connect)\b"
)


def _says(text: str, phrases: tuple[str, ...]) -> bool:
    """Whole words or phrases only ("deal" is not in "ideally")."""
    return any(re.search(rf"(?<!\w){re.escape(p)}(?!\w)", text, re.IGNORECASE) for p in phrases)


def mock_classify_reply(context: dict[str, Any]) -> ProposalReplyIntent:
    text = str(context.get("client_message") or "").strip()
    lowered = text.lower()
    if _says(lowered, _ACCEPT_PHRASES):
        return ProposalReplyIntent(kind="accept")
    if _says(lowered, _REJECT_PHRASES):
        return ProposalReplyIntent(kind="reject")
    if lowered.endswith("?") and not _says(lowered, _CHANGE_VERBS) and not _REQUEST_QUESTION.search(lowered):
        if _says(lowered, _UNANSWERABLE):
            return ProposalReplyIntent(kind="question")  # the proposal does not say
        proposal = context.get("proposal") or {}
        for entry in proposal.get("requests", []):
            if _says(lowered, (str(entry["id"]).lower(),)) and entry.get("explanation"):
                answer = " ".join(filter(None, (entry["explanation"], entry.get("alternative"))))
                return ProposalReplyIntent(kind="question", answer=answer)
        return ProposalReplyIntent(
            kind="question",
            answer="Everything included is listed in your proposal, under each use case and in the Phase 1 deliverables.",
        )
    drops = [r.upper() for r in re.findall(r"\b[rR]\d{1,2}\b", text)] if _says(lowered, _REMOVE_WORDS) else []
    if drops:
        return ProposalReplyIntent(kind="change", drop_requests=drops)
    if _says(lowered, _REMOVE_WORDS + _CHEAPER_WORDS) or "phase" in lowered:
        return ProposalReplyIntent(kind="change", changes=[_clip(text, 200)])
    if _says(lowered, _ADD_WORDS):
        return ProposalReplyIntent(kind="change", new_requests=[_clip(text, 200)])
    if len(lowered.split()) >= 4:
        return ProposalReplyIntent(kind="change", changes=[_clip(text, 200)])
    return ProposalReplyIntent(kind="unclear")


def _matches_use_case(text: str, uc: DevisedUseCase) -> bool:
    return uc.ref.lower() in text.lower() or bool(_stems(text) & _stems(uc.name))


def mock_revise_proposal(payload: dict[str, Any]) -> ProposalDraft:
    """Rebuild from the updated requests, then apply each numbered change in a simple, visible way."""
    draft = mock_devise_proposal(payload)
    business = str((payload.get("client_intake") or {}).get("business_name") or "your business")
    notes: list[RevisionNote] = []
    for change in payload.get("requested_changes") or []:
        cid, text = str(change.get("id")), str(change.get("text") or "")
        lowered = text.lower()
        others = draft.use_cases[1:]
        if _says(lowered, _REMOVE_WORDS) and (target := next((u for u in others if _matches_use_case(text, u)), None)):
            draft.use_cases.remove(target)
            for cov in draft.request_coverage:
                if cov.use_case_ref == target.ref:
                    cov.use_case_ref = draft.use_cases[0].ref
                    cov.explanation = f"{draft.use_cases[0].ref} ({draft.use_cases[0].name}) now handles this."
            notes.append(RevisionNote(change_id=cid, outcome="done", explanation=f"Removed {target.name} from the proposal."))
        elif _says(lowered, _CHEAPER_WORDS):
            movable = [u for u in others if u.phase == 1]
            for uc in movable:
                uc.phase = 2
            if movable:
                notes.append(RevisionNote(
                    change_id=cid, outcome="partly",
                    explanation=f"Moved {_join([u.name for u in movable])} to phase 2, so the Phase 1 build is smaller.",
                ))
            else:
                notes.append(RevisionNote(
                    change_id=cid, outcome="not_possible",
                    explanation="Phase 1 is already the smallest useful scope; removing more would leave your main request unsolved.",
                ))
        elif _says(lowered, _SOONER_WORDS) and (later := [u for u in others if u.phase == 2]):
            for uc in later:
                uc.phase = 1
            notes.append(RevisionNote(
                change_id=cid, outcome="done", explanation=f"Moved {_join([u.name for u in later])} into phase 1.",
            ))
        else:
            notes.append(RevisionNote(
                change_id=cid, outcome="done", explanation=f"Updated this version to reflect: {_clip(text, 150)}",
            ))
    _finish(draft, business)
    draft.revision_notes = notes
    return draft




def mock_critique_proposal(review: dict[str, Any]) -> CriticVerdict:
    return CriticVerdict()

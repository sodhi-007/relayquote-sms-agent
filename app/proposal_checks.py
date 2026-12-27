"""Plain-Python checks every AI-written proposal draft must pass before it is priced or sent.

Each problem is returned as a short, specific sentence. The agent sends those sentences back to
the AI in a repair round, so they are written as instructions the AI can act on.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

from app.schemas import ProposalDraft, RequestCoverage, SpecificRequest

# The building blocks the pricing code knows how to price. The AI may only use these.
KNOWN_COMPONENTS: dict[str, str] = {
    "llm_fast": "a fast, low-cost AI model for routine text tasks (replies, summaries, classification)",
    "llm_frontier": "a top-tier AI model for hard reasoning, long documents or complex drafting",
    "postgres_pgvector": "a database with search over the client's documents and data (retrieval / knowledge base)",
    "webhook_integrations": "connectors to the client's existing software (CRM, email, calendars, spreadsheets, APIs)",
    "ocr_api": "reading scanned documents, PDFs, invoices and forms",
    "tts_voice": "voice: phone calls, speech-to-text and text-to-speech",
    "twilio_sms": "SMS and WhatsApp messaging",
}

MAX_USE_CASES = 5
MIN_DELIVERABLES, MAX_DELIVERABLES = 3, 6
MAX_DISCOVERY_ITEMS = 3
MAX_LIST_ITEMS = 8  # constraints, assumptions
SUMMARY_MAX_WORDS = 90
HOW_IT_WORKS_MAX_WORDS = 70
MAX_NAME_CHARS = 80
MAX_TEXT_CHARS = 450  # problem_solved, explanation, alternative, deliverables, list items

_REF_RE = re.compile(r"^UC\d{1,2}$")
# Prices only ever come from code: no currency amounts in anything the AI writes, except
# figures the client stated themselves (e.g. "$12k in overdue invoices"), which it may quote.
_MONEY_RE = re.compile(
    r"[$€£¥]\s?\d[\d,.]*(?:\s?[km]\b)?|\b\d[\d,.]*\s?(?:k\s)?(?:usd|cad|eur|gbp|dollars?|bucks)\b",
    re.IGNORECASE,
)
_PROMISE_RE = re.compile(
    r"\bguarantee(?:s|d)?\b|\b100\s?%|\brisk[- ]free\b|\bzero (?:errors|mistakes|risk)\b"
    r"|\bensur(?:e|es|ing) (?:correct|accurate|error[- ]free) (?:answers|responses|replies)\b"
    r"|\bnever (?:fails?|makes? mistakes|wrong)\b|\bperfect accuracy\b",
    re.IGNORECASE,
)


# Paid add-ons the AI may only pick when the client explicitly asked for them. Being located in
# Canada is not a residency requirement; "data must stay in Canada" is.
_RESIDENCY_RE = re.compile(
    r"residen(?:cy|t)|\bpipeda\b|\bphipa\b|\blaw\s*25\b|\bon[- ]?prem"
    r"|\b(?:stay|stays|stored|store|hosted|host|kept|keep|remain|remains|reside|located)\s+"
    r"(?:\w+\s+){0,3}(?:in|within)\s+canada"
    r"|\bcanadian\s+(?:servers?|hosting|data\s*cent(?:er|re)s?|cloud|region)",
    re.IGNORECASE,
)
_PRIVATE_HOSTING_RE = re.compile(
    r"\bon[- ]?prem|\bself[- ]?host|\bprivate\s+(?:cloud|servers?|llm|models?|deployment|hosting)"
    r"|\bown\s+(?:servers?|infrastructure|data\s*cent(?:er|re))|\bair[- ]?gapped"
    r"|\bnever\s+leaves?\b|\b(?:must|should|cannot|can't|can\s?not)\s+(?:not\s+)?leave\b",
    re.IGNORECASE,
)
# A commitment to supply private hosting ("we will use private hosting"). Sentences that state
# a requirement or an exclusion ("strict residency requires private hosting, which is not
# included") are honest answers, not commitments. A Canadian region can use ordinary cloud hosting.
_PRIVATE_COMMITMENT_RE = re.compile(
    r"\b(?:using|uses|via|includes?|provides?|we will use|we'll use) (?:a )?"
    r"(?:private (?:hosting|servers?|llm)|self[- ]hosted (?:model|server))\b", re.I
)
_EXCLUSION_RE = re.compile(
    r"\bnot\b|n't\b|\bno\b|\bwithout\b|\boutside\b|\bexclud|\bseparate\b|\bout of scope\b|\bextra\b|\badditional\b",
    re.I,
)


def _promises_private_hosting(text: str) -> bool:
    return any(
        _PRIVATE_COMMITMENT_RE.search(sentence) and not _EXCLUSION_RE.search(sentence)
        for sentence in re.split(r"(?<=[.!?;])\s+", text)
    )

# When the AI answers one request twice, keep the more cautious answer.
_CAUTION = {"covered": 0, "covered_with_constraint": 1, "not_feasible_now": 2}


def normalize_draft(draft: ProposalDraft, requests: list[SpecificRequest], client_text: str = "") -> list[str]:
    """Fix, in place, mistakes code can fix safely, before the checks run. Returns what changed.

    The AI often answers one request twice when two use cases help with it; a repair round tends
    to send the same draft back, so code keeps one answer instead of rejecting the draft. Paid
    add-ons the client never asked for are removed, so the price reflects what they asked for.
    """
    notes: list[str] = []
    known = {r.id for r in requests}

    kept: dict[str, RequestCoverage] = {}
    for cov in draft.request_coverage:
        if cov.request_id not in known:
            notes.append(f"dropped an answer to unknown request {cov.request_id}")
            continue
        previous = kept.get(cov.request_id)
        if previous is None:
            kept[cov.request_id] = cov
            continue
        notes.append(f"merged a duplicate answer for {cov.request_id}")
        if _CAUTION[cov.status] > _CAUTION[previous.status]:
            kept[cov.request_id] = cov
    draft.request_coverage = list(kept.values())

    use_cases = {uc.ref: uc for uc in draft.use_cases}
    for uc in draft.use_cases:
        unknown = [r for r in uc.addresses_requests if r not in known]
        if unknown:
            notes.append(f"{uc.ref}: dropped unknown request ids {unknown}")
            uc.addresses_requests = [r for r in uc.addresses_requests if r in known]
    for cov in draft.request_coverage:
        uc = use_cases.get(cov.use_case_ref or "")
        if uc is not None and cov.status != "not_feasible_now" and cov.request_id not in uc.addresses_requests:
            uc.addresses_requests.append(cov.request_id)

    if "canada_residency" in draft.sizing.compliance_flags and not _RESIDENCY_RE.search(client_text):
        draft.sizing.compliance_flags = [f for f in draft.sizing.compliance_flags if f != "canada_residency"]
        notes.append("removed canada_residency: the client did not ask for data to stay in Canada")
    if draft.sizing.hosting_mode == "private_llm" and not _PRIVATE_HOSTING_RE.search(client_text):
        draft.sizing.hosting_mode = "cloud"
        notes.append("removed private hosting: the client did not ask for it")
    return notes


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def _invented_amounts(text: str, client_text: str) -> list[str]:
    """Currency amounts in ``text`` that the client never wrote."""
    stated = _compact(client_text)
    return [m.group(0) for m in _MONEY_RE.finditer(text) if _compact(m.group(0).rstrip(".,")) not in stated]


def _words(text: str) -> int:
    return len((text or "").split())


def _texts(draft: ProposalDraft) -> Iterable[tuple[str, str]]:
    """Every AI-written string, labelled with where it is."""
    yield "executive_summary", draft.executive_summary
    for uc in draft.use_cases:
        for field in ("name", "problem_solved", "how_it_works"):
            yield f"{uc.ref}.{field}", getattr(uc, field)
    for cov in draft.request_coverage:
        yield f"{cov.request_id} explanation", cov.explanation
        yield f"{cov.request_id} alternative", cov.alternative
    for i, item in enumerate(draft.discovery_items, start=1):
        yield f"discovery item {i}", f"{item.title} {item.reason}"
    for name in ("constraints", "assumptions", "phase1_deliverables"):
        for i, text in enumerate(getattr(draft, name), start=1):
            yield f"{name}[{i}]", text
    for note in draft.revision_notes:
        yield f"{note.change_id} revision note", note.explanation


def validate_draft(
    draft: ProposalDraft,
    requests: list[SpecificRequest],
    catalog_ids: set[str],
    client_text: str = "",
    change_ids: Optional[list[str]] = None,
) -> list[str]:
    """Return every problem found (empty list = the draft can be priced and sent).

    ``client_text`` is everything the client wrote; amounts found there may be quoted back.
    ``change_ids`` (C1, C2, ...) are the changes a revision must answer, one note each.
    """
    errors: list[str] = []
    request_ids = [r.id for r in requests]
    known_requests = set(request_ids)

    # 1. Use cases: count, refs, components, catalog ids, phases.
    if not draft.use_cases:
        errors.append("Propose at least one use case.")
    if len(draft.use_cases) > MAX_USE_CASES:
        errors.append(f"Propose at most {MAX_USE_CASES} use cases (found {len(draft.use_cases)}).")
    refs = [uc.ref for uc in draft.use_cases]
    for ref in refs:
        if not _REF_RE.match(ref or ""):
            errors.append(f"Use case ref {ref!r} must look like UC1, UC2, ...")
    duplicates = sorted({r for r in refs if refs.count(r) > 1})
    if duplicates:
        errors.append(f"Use case refs must be unique; duplicated: {', '.join(duplicates)}.")
    ref_set = set(refs)
    for uc in draft.use_cases:
        unknown = [c for c in uc.components if c not in KNOWN_COMPONENTS]
        if unknown:
            errors.append(
                f"{uc.ref} uses unknown components {unknown}; use only: {', '.join(KNOWN_COMPONENTS)}."
            )
        if not uc.components:
            errors.append(f"{uc.ref} must list at least one component.")
        if uc.catalog_id and uc.catalog_id not in catalog_ids:
            errors.append(f"{uc.ref} catalog_id {uc.catalog_id!r} is not in the catalog; use null for a new use case.")
        bad_reqs = [r for r in uc.addresses_requests if r not in known_requests]
        if bad_reqs:
            errors.append(f"{uc.ref} addresses unknown request ids {bad_reqs}.")
    if draft.use_cases and not any(uc.phase == 1 for uc in draft.use_cases):
        errors.append("At least one use case must be in phase 1.")

    # 2. Every client request answered exactly once.
    seen: dict[str, int] = {}
    for cov in draft.request_coverage:
        seen[cov.request_id] = seen.get(cov.request_id, 0) + 1
        if cov.request_id not in known_requests:
            errors.append(f"request_coverage mentions {cov.request_id}, which is not one of the client's requests.")
            continue
        if cov.status in ("covered", "covered_with_constraint"):
            if not cov.use_case_ref:
                errors.append(f"{cov.request_id} is {cov.status} but has no use_case_ref.")
            elif cov.use_case_ref not in ref_set:
                errors.append(f"{cov.request_id} points to {cov.use_case_ref}, which is not a proposed use case.")
        if cov.status == "not_feasible_now" and not cov.alternative.strip():
            errors.append(f"{cov.request_id} is not_feasible_now and must offer an alternative.")
        if len(cov.explanation.strip()) < 15:
            errors.append(f"{cov.request_id} needs a real explanation of how it is handled.")
    for rid in request_ids:
        if seen.get(rid, 0) == 0:
            errors.append(f"Request {rid} is not answered; add exactly one request_coverage entry for it.")
        elif seen[rid] > 1:
            errors.append(f"Request {rid} is answered {seen[rid]} times; keep exactly one entry.")

    # 2b. A revision answers every requested change exactly once.
    changes = list(change_ids or [])
    noted: dict[str, int] = {}
    for note in draft.revision_notes:
        noted[note.change_id] = noted.get(note.change_id, 0) + 1
        if note.change_id not in changes:
            errors.append(f"revision_notes mentions {note.change_id}, which is not one of the requested changes.")
        elif len(note.explanation.strip()) < 15:
            errors.append(f"{note.change_id} needs a real explanation of what changed.")
    for cid in changes:
        if noted.get(cid, 0) == 0:
            errors.append(f"Change {cid} is not answered; add exactly one revision_notes entry for it.")
        elif noted[cid] > 1:
            errors.append(f"Change {cid} is answered {noted[cid]} times; keep exactly one entry.")

    # 3. Discovery items.
    if len(draft.discovery_items) > MAX_DISCOVERY_ITEMS:
        errors.append(f"Use at most {MAX_DISCOVERY_ITEMS} discovery items.")
    for item in draft.discovery_items:
        if item.request_id and item.request_id not in known_requests:
            errors.append(f"Discovery item {item.title!r} points to unknown request {item.request_id}.")

    # 4. Deliverables and list sizes.
    n = len(draft.phase1_deliverables)
    if not MIN_DELIVERABLES <= n <= MAX_DELIVERABLES:
        errors.append(f"List {MIN_DELIVERABLES}-{MAX_DELIVERABLES} phase 1 deliverables (found {n}).")
    for name in ("constraints", "assumptions"):
        if len(getattr(draft, name)) > MAX_LIST_ITEMS:
            errors.append(f"Keep {name} to at most {MAX_LIST_ITEMS} items.")

    # 5-7. Wording: no prices, no absolute promises, length limits.
    if _words(draft.executive_summary) > SUMMARY_MAX_WORDS:
        errors.append(f"executive_summary must be at most {SUMMARY_MAX_WORDS} words.")
    if not draft.executive_summary.strip():
        errors.append("executive_summary is empty.")
    for uc in draft.use_cases:
        if _words(uc.how_it_works) > HOW_IT_WORKS_MAX_WORDS:
            errors.append(f"{uc.ref}.how_it_works must be at most {HOW_IT_WORKS_MAX_WORDS} words.")
        if len(uc.name) > MAX_NAME_CHARS:
            errors.append(f"{uc.ref}.name must be at most {MAX_NAME_CHARS} characters.")
    for where, text in _texts(draft):
        if not text:
            continue
        invented = _invented_amounts(text, client_text)
        if invented:
            errors.append(
                f"{where} mentions the amount {invented[0]!r}; remove it. Prices are added separately, "
                "and only figures the client stated may be quoted."
            )
        if draft.sizing.hosting_mode == "cloud" and _promises_private_hosting(text):
            errors.append(f"{where} promises private hosting outside the priced cloud scope. Describe the cloud prerequisite.")
        if _PROMISE_RE.search(text):
            errors.append(f"{where} uses an absolute promise phrase. Omit the phrase even if declining a request; describe the limitation or human review instead.")
        if not where.endswith(("executive_summary", "how_it_works")) and len(text) > MAX_TEXT_CHARS:
            errors.append(f"{where} must be at most {MAX_TEXT_CHARS} characters.")

    return errors


MAX_ANSWER_CHARS = 400


def check_answer(answer: str, allowed_text: str) -> list[str]:
    """Rules for the AI's answer to a client's question about their proposal.

    Only currency amounts present in the supplied proposal pricing may be quoted.
    """
    errors: list[str] = []
    text = (answer or "").strip()
    if not text:
        return ["The answer is empty."]
    if len(text) > MAX_ANSWER_CHARS:
        errors.append(f"The answer must be at most {MAX_ANSWER_CHARS} characters.")
    quoted = [m.group(0).rstrip(".,") for m in _MONEY_RE.finditer(text)]
    allowed = {_compact(m.group(0).rstrip(".,")) for m in _MONEY_RE.finditer(allowed_text)}
    invented = [amount for amount in quoted if _compact(amount) not in allowed]
    if invented:
        errors.append(f"The answer mentions the amount {invented[0]!r}, which is not in the proposal.")
    if _PROMISE_RE.search(text):
        errors.append("The answer makes an absolute promise.")
    return errors

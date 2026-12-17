"""Intake record rules: field definitions, merging, required-field checks and summaries.

Pure functions only (no database, no network) so the form, the template file, chat text and the
mock extractor all share one definition of what a complete intake is.
"""

from __future__ import annotations

import re
from typing import Optional

from app.schemas import ExtractedIntake, IntakeFormInput, IntakeRecord, RequestSource, SpecificRequest

# Labels are shared by the web form, the downloadable template and the offline mock extractor.
FIELD_LABELS: dict[str, str] = {
    "business_name": "Business name",
    "business_description": "What does your business do?",
    "workflows": "Which workflows do you want to improve?",
    "pain_points": "Biggest pain points or bottlenecks",
    "team_size": "Team size (people who would use the AI)",
    "systems_used": "Tools and systems you use",
    "monthly_volume": "Monthly volume (messages, documents, tickets or calls)",
    "compliance": "Compliance or data requirements",
    "timeline": "Timeline",
    "budget": "Budget range",
}
REQUEST_LABEL = "Specific request"
TEMPLATE_REQUEST_ROWS = 5

REQUIRED_INTAKE_FIELDS: tuple[str, ...] = (
    "business_description",
    "workflows",
    "pain_points",
    "team_size",
    "systems_used",
)
_FRIENDLY_NAMES: dict[str, str] = {
    "business_description": "what your business does",
    "workflows": "which workflows you want to improve",
    "pain_points": "your biggest pain points",
    "team_size": "your team size",
    "systems_used": "the tools and systems you use",
}
MAX_REQUESTS = 15
MAX_FIELD_CHARS = 2000
# A chat message at least this long is treated as an intake attempt rather than small talk.
INTAKE_TEXT_MIN_WORDS = 25

_SCALAR_FIELDS = (
    "business_name",
    "business_description",
    "workflows",
    "pain_points",
    "monthly_volume",
    "compliance",
    "timeline",
    "budget",
)
_LABEL_LINE_RE = re.compile(r"^\s*[A-Za-z][\w /&'()?-]{1,60}:\s*\S", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*•]+|\d+[.)])\s*")
_LIST_SPLIT_RE = re.compile(r"[,;\n]+")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def looks_like_intake(text: str) -> bool:
    """True for a message worth sending to the extractor: long prose, or 2+ "Label: value" lines."""
    text = text or ""
    return len(text.split()) >= INTAKE_TEXT_MIN_WORDS or len(_LABEL_LINE_RE.findall(text)) >= 2


def missing_fields(record: Optional[IntakeRecord]) -> list[str]:
    if record is None:
        return list(REQUIRED_INTAKE_FIELDS)
    missing = []
    for field in REQUIRED_INTAKE_FIELDS:
        value = getattr(record, field)
        if value is None or (isinstance(value, (str, list)) and not value):
            missing.append(field)
    return missing


def describe_missing(fields: list[str]) -> str:
    names = [_FRIENDLY_NAMES.get(f, f.replace("_", " ")) for f in fields]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def split_list(text: str) -> list[str]:
    return [item.strip() for item in _LIST_SPLIT_RE.split(text or "") if item.strip()]


def split_requests(text: str) -> list[str]:
    """One request per line; bullets and numbering are stripped."""
    lines = [_BULLET_RE.sub("", line).strip() for line in (text or "").splitlines()]
    return [line for line in lines if len(line) >= 3]


def merge_intake(
    base: Optional[IntakeRecord],
    extracted: ExtractedIntake,
    source: RequestSource,
) -> IntakeRecord:
    """Newer non-empty values win; tools and requests accumulate without duplicates."""
    merged = (base or IntakeRecord()).model_copy(deep=True)

    for field in _SCALAR_FIELDS:
        value = (getattr(extracted, field) or "").strip()
        if value:
            setattr(merged, field, value[:MAX_FIELD_CHARS])
    if extracted.team_size and extracted.team_size > 0:
        merged.team_size = extracted.team_size

    seen_tools = {_norm(t) for t in merged.systems_used}
    for tool in extracted.systems_used:
        tool = tool.strip()[:80]
        if tool and _norm(tool) not in seen_tools:
            merged.systems_used.append(tool)
            seen_tools.add(_norm(tool))

    seen_requests = {_norm(r.text) for r in merged.specific_requests}
    for text in extracted.specific_requests:
        text = text.strip()[:400]
        if not text or _norm(text) in seen_requests or len(merged.specific_requests) >= MAX_REQUESTS:
            continue
        merged.specific_requests.append(
            SpecificRequest(id=f"R{len(merged.specific_requests) + 1}", text=text, source=source)
        )
        seen_requests.add(_norm(text))
    return merged


def extracted_from_form(form: IntakeFormInput) -> ExtractedIntake:
    return ExtractedIntake(
        business_name=form.business_name,
        business_description=form.business_description,
        workflows=form.workflows,
        pain_points=form.pain_points,
        team_size=form.team_size,
        systems_used=split_list(form.systems_used),
        monthly_volume=form.monthly_volume,
        compliance=form.compliance,
        timeline=form.timeline,
        budget=form.budget,
        specific_requests=split_requests(form.specific_requests),
    )


def intake_summary(record: IntakeRecord) -> str:
    """Plain-text summary for Angad's emails and the handoff record."""
    lines = []
    for field, label in FIELD_LABELS.items():
        value = getattr(record, field)
        if isinstance(value, list):
            value = ", ".join(value)
        if value not in (None, ""):
            lines.append(f"{label} {value}" if label.endswith("?") else f"{label}: {value}")
    if record.specific_requests:
        lines.append("Specific requests:")
        lines.extend(f"  {r.id}. {r.text}" for r in record.specific_requests)
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# Offline extractor used when MOCK_LLM=true: reads "Label: value" lines (the template format)
# ---------------------------------------------------------------------------------------------

_LABEL_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("business name", "business_name"),
    ("what does your business do", "business_description"),
    ("business description", "business_description"),
    ("workflow", "workflows"),
    ("pain point", "pain_points"),
    ("bottleneck", "pain_points"),
    ("team size", "team_size"),
    ("tools", "systems_used"),
    ("systems", "systems_used"),
    ("monthly volume", "monthly_volume"),
    ("volume", "monthly_volume"),
    ("compliance", "compliance"),
    ("timeline", "timeline"),
    ("budget", "budget"),
    ("specific request", "specific_requests"),
    ("request", "specific_requests"),
)
_TEAM_RE = re.compile(r"(?i)\b(\d{1,6})\s*(?:people|persons|employees|staff|users|person team)\b|\bteam of (\d{1,6})\b")


def mock_extract_intake(text: str, asked_fields: Optional[list[str]] = None) -> ExtractedIntake:
    """Deterministic stand-in for the AI extractor (tests and offline demos)."""
    found: dict[str, object] = {"systems_used": [], "specific_requests": []}
    unlabeled: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        label, sep, value = line.partition(":")
        field = None
        if sep and value.strip():
            lowered = label.lower()
            field = next((f for kw, f in _LABEL_KEYWORDS if kw in lowered), None)
        if field is None:
            unlabeled.append(line)
            continue
        value = value.strip()
        if field == "systems_used":
            found["systems_used"] = list(found["systems_used"]) + split_list(value.replace("|", ","))  # type: ignore[arg-type]
        elif field == "specific_requests":
            found["specific_requests"] = list(found["specific_requests"]) + [value]  # type: ignore[arg-type]
        elif field == "team_size":
            digits = re.search(r"\d+", value)
            found["team_size"] = int(digits.group()) if digits else None
        else:
            found[field] = value

    free_text = " ".join(unlabeled)
    if "team_size" not in found:
        match = _TEAM_RE.search(text or "")
        if match:
            found["team_size"] = int(match.group(1) or match.group(2))
    if free_text:
        asked = asked_fields or []
        if len(asked) == 1 and asked[0] in _SCALAR_FIELDS:
            found.setdefault(asked[0], free_text)  # a direct answer to the one field we asked for
        elif len(asked) == 1 and asked[0] == "systems_used":
            found["systems_used"] = list(found["systems_used"]) + split_list(free_text)  # type: ignore[arg-type]
        elif len(free_text.split()) >= INTAKE_TEXT_MIN_WORDS:
            found.setdefault("business_description", free_text[:MAX_FIELD_CHARS])
    return ExtractedIntake.model_validate(found)

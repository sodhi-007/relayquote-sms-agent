"""Station 4: Deterministic Ontario Underwriting Validators, RIBO/OTL Guard, SMS Formatter & PIPEDA Logger."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 1. Required Ontario Auto Pre-Quote Fields & Constants
# ---------------------------------------------------------------------------

REQUIRED_FIELDS: tuple[str, ...] = (
    "postal_code",
    "driver_age",
    "licence_class",
    "vehicle_year",
    "vehicle_make_model",
    "at_fault_claims_5yr",
)

FIELD_PROMPTS: dict[str, str] = {
    "postal_code": "your Ontario postal code (e.g., M5V 2T6)",
    "driver_age": "your age",
    "licence_class": "your licence class (G1, G2, or G)",
    "vehicle_year": "your vehicle year",
    "vehicle_make_model": "your vehicle make and model (e.g., Honda Civic)",
    "at_fault_claims_5yr": "how many at-fault claims you've had in the past 5 years",
}

ONTARIO_POSTAL_RE = re.compile(r"^[KLMNP]\d[A-Z]\s?\d[A-Z]\d$", re.IGNORECASE)
CANADIAN_POSTAL_ANY_RE = re.compile(r"^[A-Z]\d[A-Z]\s?\d[A-Z]\d$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# 2. PIPEDA Privacy: Phone Hashing/Masking & PII Log Redaction (NFR-1, NFR-3)
# ---------------------------------------------------------------------------

# Order matters: redact 15-character Ontario licence numbers BEFORE phone numbers.
_ONTARIO_LICENCE_RE = re.compile(r"\b[A-Za-z]\d{4}[-\s]?\d{5}[-\s]?\d{5}\b")
_GENERIC_LICENCE_RE = re.compile(
    r"(?i)\b((?:driver'?s?\s*)?(?:licen[cs]e|dl)(?:\s*(?:number|no\.?|#|id))?\s*[:=#-]?\s*)"
    r"([A-Z0-9][A-Z0-9-]{5,18})\b"
)
_POSTAL_CODE_LOG_RE = re.compile(r"\b[A-Za-z]\d[A-Za-z]\s?\d[A-Za-z]\d\b")
_PHONE_LOG_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?![A-Za-z0-9-])"
)


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone.strip())
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else phone.strip()


def hash_phone(phone: str, salt: str) -> str:
    normalized = normalize_phone(phone)
    return hashlib.sha256(f"{salt}:{normalized}".encode("utf-8")).hexdigest()


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if len(digits) >= 4:
        return f"***-{digits[-4:]}"
    return "***"


def redact_pii(text: str) -> str:
    """Scrub phone numbers, Canadian postal codes, and licence-like strings."""
    if not text:
        return text
    scrubbed = _ONTARIO_LICENCE_RE.sub("[REDACTED_LICENCE]", text)
    scrubbed = _GENERIC_LICENCE_RE.sub(r"\1[REDACTED_LICENCE]", scrubbed)
    scrubbed = _POSTAL_CODE_LOG_RE.sub("[REDACTED_POSTAL]", scrubbed)
    scrubbed = _PHONE_LOG_RE.sub("[REDACTED_PHONE]", scrubbed)
    return scrubbed


def redact_structure(value: Any) -> Any:
    """Recursively redact PII from dicts, lists, tuples, and strings."""
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, dict):
        return {k: redact_structure(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_structure(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_structure(item) for item in value)
    return value


class PIIRedactingFilter(logging.Filter):
    """Logging filter that guarantees no unredacted PII leaves the application."""

    _EXTRA_FIELDS = (
        "conversation_id",
        "tenant_id",
        "workflow_step",
        "consent_status",
        "latency_ms",
        "llm_called",
        "event",
        "handoff_reason",
        "detail",
        "phone_masked",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_pii(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = redact_structure(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(redact_structure(a) for a in record.args)
        for attr in self._EXTRA_FIELDS:
            if hasattr(record, attr):
                setattr(record, attr, redact_structure(getattr(record, attr)))
        return True


class JSONLogFormatter(logging.Formatter):
    """Structured JSON formatter with NFR-3 observability fields and defensive PII redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_pii(record.getMessage()),
            "conversation_id": getattr(record, "conversation_id", None),
            "workflow_step": getattr(record, "workflow_step", None),
            "latency_ms": getattr(record, "latency_ms", None),
            "llm_called": getattr(record, "llm_called", False),
        }
        for optional_key in ("tenant_id", "event", "consent_status", "handoff_reason", "detail"):
            val = getattr(record, optional_key, None)
            if val is not None:
                payload[optional_key] = val
        return json.dumps(redact_structure(payload), default=str)


def get_logger(name: str = "relayquote") -> logging.Logger:
    logger = logging.getLogger(name)
    if not getattr(logger, "_relayquote_configured", False):
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONLogFormatter())
        handler.addFilter(PIIRedactingFilter())
        logger.addHandler(handler)
        logger.addFilter(PIIRedactingFilter())
        setattr(logger, "_relayquote_configured", True)
    return logger


# ---------------------------------------------------------------------------
# 3. Plain-Text SMS Formatting & <= 160-Char Enforcement (NFR-2)
# ---------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_MD_QUOTE_RE = re.compile(r"(?m)^\s*>\s+")
_MD_BOLD_ITALIC_RE = re.compile(r"(\*\*|__|\*|_|`|~~)")


def has_markdown(text: str) -> bool:
    """Detect common Markdown formatting tokens (for validation & tests)."""
    patterns = (
        r"\*\*[^*]+\*\*",
        r"__[^_]+__",
        r"(?<!\w)\*[^*\n]+\*(?!\w)",
        r"`[^`]+`",
        r"(?m)^\s*#{1,6}\s+",
        r"(?m)^\s*[-*•]\s+",
        r"\[[^\]]+\]\([^)]+\)",
    )
    return any(re.search(p, text) for p in patterns)


def format_sms(text: str, max_len: int = 160) -> str:
    """Strip Markdown syntax and enforce a strict <= 160-character plain-text SMS cap."""
    cleaned = text or ""
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BULLET_RE.sub("", cleaned)
    cleaned = _MD_QUOTE_RE.sub("", cleaned)
    cleaned = _MD_BOLD_ITALIC_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if len(cleaned) <= max_len:
        return cleaned

    cutoff = max_len - 3
    truncated = cleaned[:cutoff].rstrip()
    last_space = truncated.rfind(" ")
    if last_space >= max_len // 2:
        truncated = truncated[:last_space].rstrip(" ,;:-")
    return f"{truncated}..."


# ---------------------------------------------------------------------------
# 4. Deterministic Ontario Underwriting Validators & Appetite Rules (FR-3, FR-4)
# ---------------------------------------------------------------------------


def _parse_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if re.fullmatch(r"-?\d+", cleaned):
            return int(cleaned)
    return None


def validate_field(field_name: str, raw_value: Any) -> tuple[bool, Any, Optional[str]]:
    """Pure-Python validator for each of the 6 Ontario auto pre-quote fields."""
    if raw_value is None:
        return False, None, None

    if field_name == "postal_code":
        s = re.sub(r"\s+", "", str(raw_value).strip().upper())
        if len(s) == 6:
            formatted = f"{s[:3]} {s[3:]}"
        else:
            formatted = str(raw_value).strip().upper()
        if ONTARIO_POSTAL_RE.match(formatted):
            return True, formatted, None
        if CANADIAN_POSTAL_ANY_RE.match(formatted):
            return (
                False,
                None,
                "We only quote Ontario auto policies (postal codes starting with K, L, M, N, or P). Please share an Ontario postal code.",
            )
        return (
            False,
            None,
            "Please share a valid Ontario postal code (e.g., M5V 2T6).",
        )

    if field_name == "driver_age":
        age = _parse_int(raw_value)
        if age is not None and 16 <= age <= 100:
            return True, age, None
        return False, None, "Driver age must be between 16 and 100. What is the primary driver's age?"

    if field_name == "licence_class":
        val = str(raw_value).strip().upper()
        if val in {"FULL G", "G LICENCE", "G LICENSE", "CLASS G"}:
            val = "G"
        elif val in {"G1 LICENCE", "G1 LICENSE", "CLASS G1"}:
            val = "G1"
        elif val in {"G2 LICENCE", "G2 LICENSE", "CLASS G2"}:
            val = "G2"
        if val in {"G1", "G2", "G"}:
            return True, val, None
        return False, None, "Please enter a valid Ontario licence class: G1, G2, or G."

    if field_name == "vehicle_year":
        year = _parse_int(raw_value)
        if year is not None and 1985 <= year <= 2027:
            return True, year, None
        return False, None, "Vehicle year must be between 1985 and 2027. What year is your vehicle?"

    if field_name == "vehicle_make_model":
        text = re.sub(r"\s+", " ", str(raw_value).strip())
        if 2 <= len(text) <= 60 and re.search(r"[A-Za-z]", text):
            return True, text, None
        return False, None, "Please share your vehicle make and model (e.g., Honda Civic)."

    if field_name == "at_fault_claims_5yr":
        claims = _parse_int(raw_value)
        if claims is not None and 0 <= claims <= 10:
            return True, claims, None
        return (
            False,
            None,
            "At-fault claims in the past 5 years must be 0 to 10. How many have you had?",
        )

    return False, None, f"Unsupported field: {field_name}"


def check_appetite(collected_fields: dict[str, Any]) -> Optional[tuple[str, str]]:
    """Deterministic hard-coded Ontario underwriting appetite triggers (FR-4.2)."""
    if collected_fields.get("licence_class") == "G1":
        return (
            "APPETITE_G1_LICENCE",
            "Driver holds an Ontario G1 licence; escalated for licensed broker underwriting review.",
        )

    claims = collected_fields.get("at_fault_claims_5yr")
    if isinstance(claims, int) and claims >= 3:
        return (
            "APPETITE_HIGH_CLAIMS",
            f"Driver reported {claims} at-fault claims in the past 5 years (>= 3 threshold).",
        )

    year = collected_fields.get("vehicle_year")
    if isinstance(year, int) and year < 1995:
        return (
            "APPETITE_CLASSIC_VEHICLE",
            f"Vehicle year {year} is prior to 1995; classic/specialty underwriting required.",
        )

    return None


def compute_missing_fields(collected_fields: dict[str, Any]) -> list[str]:
    """Deterministically compute which of the 6 required fields are still missing."""
    return [field for field in REQUIRED_FIELDS if field not in collected_fields or collected_fields[field] is None]


# ---------------------------------------------------------------------------
# 5. Deterministic RIBO/OTL Advice-Scope & Escalation Guard (FR-5.1)
# ---------------------------------------------------------------------------

_ADVICE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:liability\s*limit|how\s+much\s+liability|enough\s+liability|"
        r"\$?1\s*m(?:illion)?\s*(?:or|vs\.?|versus)\s*\$?2\s*m(?:illion)?|"
        r"1m\s*(?:or|vs\.?)\s*2m|third[\s-]party\s+liability)\b"
    ),
    re.compile(
        r"(?i)\b(?:what\s+deductible|which\s+deductible|best\s+deductible|"
        r"deductible\s+(?:should|do\s+i|recommend|advice|is\s+better)|"
        r"should\s+i\s+(?:pick|choose|get|take|go\s+with|use)\s+(?:a\s+)?\$?\d+\s*deductible|"
        r"\$?500\s*(?:or|vs\.?|versus)\s*\$?1,?000(?:\s+deductible)?)\b"
    ),
    re.compile(
        r"(?i)\b(?:should\s+i\s+(?:get|add|drop|remove|keep|buy|carry|include)\s+"
        r"(?:collision|comprehensive|full\s+coverage|accident\s+benefits|rental|glass|opcf|endorsement|liability)|"
        r"do\s+i\s+need\s+(?:collision|comprehensive|full\s+coverage|extra\s+coverage|more\s+coverage|2m|2\s*million)|"
        r"(?:recommend|suggest|advise)\s+(?:a\s+)?(?:coverage|policy|deductible|limit|plan)|"
        r"what\s+coverage\s+(?:should|do\s+i\s+need|is\s+best|would\s+you)|"
        r"am\s+i\s+covered\s+(?:if|for|when)|does\s+(?:this|my)\s+policy\s+cover|"
        r"coverage\s+advice|policy\s+interpretation)\b"
    ),
)

_HUMAN_REQUEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:talk\s+to\s+(?:a\s+)?(?:human|person|broker|agent|someone|rep|representative)|"
        r"speak\s+(?:to|with)\s+(?:a\s+)?(?:human|person|broker|agent|someone|rep|representative)|"
        r"real\s+(?:human|person)|live\s+(?:agent|broker|person)|"
        r"human\s+(?:broker|agent|please)|connect\s+me\s+(?:to|with)\s+(?:a\s+)?(?:broker|human|agent)|"
        r"transfer\s+me\s+to\s+(?:a\s+)?(?:broker|human|agent)|get\s+me\s+a\s+broker|call\s+me\s+instead)\b"
    ),
)

_FRUSTRATED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:this\s+is\s+(?:useless|ridiculous|stupid|terrible|awful|broken|garbage|trash)|"
        r"waste\s+of\s+(?:my\s+)?time|stop\s+wasting\s+my\s+time|"
        r"(?:so|really|very)\s+frustrated|i'?m\s+(?:frustrated|fed\s+up|furious|pissed|angry|sick\s+of\s+this)|"
        r"useless\s+bot|annoying\s+bot|hate\s+this\s+bot|terrible\s+service|wtf|bullshit)\b"
    ),
)


def detect_handoff_intent(text: str) -> Optional[tuple[str, str]]:
    """Pure-Python defense-in-depth detector for RIBO/OTL advice traps and broker escalations."""
    if not text:
        return None

    for pattern in _ADVICE_PATTERNS:
        if pattern.search(text):
            return (
                "RIBO_ADVICE_REQUEST",
                "Customer requested personalized coverage advice or policy interpretation (RIBO/OTL restricted).",
            )

    for pattern in _HUMAN_REQUEST_PATTERNS:
        if pattern.search(text):
            return (
                "CUSTOMER_REQUESTED_HUMAN",
                "Customer explicitly requested to speak with a licensed human broker.",
            )

    for pattern in _FRUSTRATED_PATTERNS:
        if pattern.search(text):
            return (
                "CUSTOMER_FRUSTRATED",
                "Customer expressed frustration; escalated proactively to a licensed broker.",
            )

    return None

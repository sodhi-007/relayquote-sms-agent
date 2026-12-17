"""Privacy, PII Redaction, Fernet Phone Encryption, SMS Formatting & Deterministic Rules."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

from app.config import Settings, get_settings

# ---------------------------------------------------------------------------
# 1. PIPEDA Privacy: Phone Normalization, Hashing, Masking, Encryption & Log Redaction
# ---------------------------------------------------------------------------

_ONTARIO_LICENCE_RE = re.compile(r"\b[A-Za-z]\d{4}[-\s]?\d{5}[-\s]?\d{5}\b")
_GENERIC_LICENCE_RE = re.compile(
    r"(?i)\b((?:driver'?s?\s*)?(?:licen[cs]e|dl)(?:\s*(?:number|no\.?|#|id))?\s*[:=#-]?\s*)"
    r"([A-Z0-9][A-Z0-9-]{5,18})\b"
)
_EMAIL_LOG_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_FERNET_TOKEN_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_-]{20,}=*\b")
_POSTAL_CODE_LOG_RE = re.compile(r"\b[A-Za-z]\d[A-Za-z]\s?\d[A-Za-z]\d\b")
_PHONE_LOG_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?![A-Za-z0-9-])"
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
BSUID_IDENTITY_PREFIX = "bsuid:"


def normalize_phone(phone: str) -> str:
    """Normalize E.164 phone numbers, stripping optional WhatsApp channel prefixes."""
    raw = (phone or "").strip()
    if raw.lower().startswith(BSUID_IDENTITY_PREFIX):
        # WhatsApp business-scoped user IDs (users who hide their number) are opaque identifiers.
        return raw
    if raw.lower().startswith("whatsapp:"):
        raw = raw[len("whatsapp:") :].strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else raw


def hash_phone(phone: str, salt: str) -> str:
    normalized = normalize_phone(phone)
    return hashlib.sha256(f"{salt}:{normalized}".encode("utf-8")).hexdigest()


def mask_phone(phone: str) -> str:
    if (phone or "").strip().lower().startswith(BSUID_IDENTITY_PREFIX):
        return "wa-user"
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 4:
        return f"***-{digits[-4:]}"
    return "***"


def _get_fernet(settings: Optional[Settings] = None) -> Fernet:
    cfg = settings or get_settings()
    explicit = (cfg.phone_encryption_key or "").strip()
    if explicit:
        return Fernet(explicit.encode("utf-8"))
    # Deterministic dev/test fallback derived from phone_hash_salt so local/CI runs never crash
    digest = hashlib.sha256(f"fernet:{cfg.phone_hash_salt}".encode("utf-8")).digest()
    derived_key = base64.urlsafe_b64encode(digest)
    return Fernet(derived_key)


def encrypt_phone(phone: str, settings: Optional[Settings] = None) -> str:
    """Encrypt raw phone (preserving whatsapp: prefix if present) for proactive Twilio REST replies."""
    raw = (phone or "").strip()
    prefix = "whatsapp:" if raw.lower().startswith("whatsapp:") else ""
    value = f"{prefix}{normalize_phone(raw)}"
    return encrypt_twilio_address(value, settings)


def encrypt_twilio_address(address: str, settings: Optional[Settings] = None) -> str:
    """Preserve the exact signed Twilio address, including channel and any short code."""
    return _get_fernet(settings).encrypt(address.encode("utf-8")).decode("utf-8")


def decrypt_phone(token: Optional[str], settings: Optional[Settings] = None) -> Optional[str]:
    if not token:
        return None
    try:
        return _get_fernet(settings).decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def redact_pii(text: str) -> str:
    """Scrub phone numbers, emails, Fernet tokens, Canadian postal codes, and licence strings."""
    if not text:
        return text
    scrubbed = _FERNET_TOKEN_RE.sub("[REDACTED_SECRET]", text)
    scrubbed = _EMAIL_LOG_RE.sub("[REDACTED_EMAIL]", scrubbed)
    scrubbed = _ONTARIO_LICENCE_RE.sub("[REDACTED_LICENCE]", scrubbed)
    scrubbed = _GENERIC_LICENCE_RE.sub(r"\1[REDACTED_LICENCE]", scrubbed)
    scrubbed = _POSTAL_CODE_LOG_RE.sub("[REDACTED_POSTAL]", scrubbed)
    scrubbed = _PHONE_LOG_RE.sub("[REDACTED_PHONE]", scrubbed)
    return scrubbed


def redact_structure(value: Any) -> Any:
    """Recursively redact PII from dicts, lists, tuples, and strings."""
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, dict):
        return {
            k: ("[REDACTED_SECRET]" if "encrypted" in str(k).lower() else redact_structure(v))
            for k, v in value.items()
        }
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
        "client_type",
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
    """Structured JSON formatter with observability fields and defensive PII redaction."""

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
        for optional_key in (
            "tenant_id",
            "event",
            "consent_status",
            "client_type",
            "handoff_reason",
            "detail",
            "job_kind",
            "job_id",
            "attempt",
        ):
            val = getattr(record, optional_key, None)
            if val is not None:
                payload[optional_key] = val
        return json.dumps(redact_structure(payload), default=str)


def get_logger(name: str = "angad_ai") -> logging.Logger:
    logger = logging.getLogger(name)
    if not getattr(logger, "_angad_ai_configured", False):
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONLogFormatter())
        handler.addFilter(PIIRedactingFilter())
        logger.addHandler(handler)
        logger.addFilter(PIIRedactingFilter())
        setattr(logger, "_angad_ai_configured", True)
    return logger


# ---------------------------------------------------------------------------
# 2. Plain-Text SMS Formatting & 160 / 320-Char Enforcement
# ---------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_MD_QUOTE_RE = re.compile(r"(?m)^\s*>\s+")
_MD_BOLD_ITALIC_RE = re.compile(r"(\*\*|\*|`|~~)")
_MD_UNDERLINE_EMPH_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")


def contains_url(text: str) -> bool:
    return bool(_URL_RE.search(text or ""))


def has_markdown(text: str) -> bool:
    """Detect common Markdown formatting tokens (ignoring underscores inside URLs)."""
    no_urls = _URL_RE.sub("", text or "")
    patterns = (
        r"\*\*[^*]+\*\*",
        r"__[^_]+__",
        r"(?<!\w)\*[^*\n]+\*(?!\w)",
        r"`[^`]+`",
        r"(?m)^\s*#{1,6}\s+",
        r"(?m)^\s*[-*•]\s+",
        r"\[[^\]]+\]\([^)]+\)",
    )
    return any(re.search(p, no_urls) for p in patterns)


def format_sms(text: str, max_len: int = 160) -> str:
    """Strip Markdown syntax while preserving URLs and enforce a strict plain-text char cap."""
    cleaned = text or ""
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BULLET_RE.sub("", cleaned)
    cleaned = _MD_QUOTE_RE.sub("", cleaned)
    cleaned = _MD_BOLD_ITALIC_RE.sub("", cleaned)
    # Strip _italic_ outside URLs without breaking underscores inside URL paths
    urls: list[str] = []

    def _hold_url(match: re.Match[str]) -> str:
        urls.append(match.group(0))
        return f"URLTOKEN{len(urls) - 1}END"

    cleaned = _URL_RE.sub(_hold_url, cleaned)
    cleaned = cleaned.replace("__", "")
    cleaned = _MD_UNDERLINE_EMPH_RE.sub(r"\1", cleaned)
    cleaned = cleaned.replace("_", " ")
    for idx, url in enumerate(urls):
        cleaned = cleaned.replace(f"URLTOKEN{idx}END", url)

    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if len(cleaned) <= max_len:
        return cleaned

    cutoff = max_len - 3
    truncated = cleaned[:cutoff].rstrip()
    last_space = truncated.rfind(" ")
    if last_space >= max_len // 2:
        truncated = truncated[:last_space].rstrip(" ,;:-")
    return f"{truncated}..."


def format_sms_auto(text: str) -> str:
    """Enforce <= 160 chars for normal turns and allow <= 320 chars only when a URL is present."""
    cap = 320 if contains_url(text) else 160
    return format_sms(text, max_len=cap)


# ---------------------------------------------------------------------------
# 3. Deterministic Human Handoff, Classification & Use-Case Selection Helpers
# ---------------------------------------------------------------------------

_HUMAN_REQUEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:talk\s+to\s+(?:a\s+)?(?:human|person|angad|founder|someone|rep|consultant)|"
        r"speak\s+(?:directly\s+)?(?:to|with)\s+(?:a\s+)?(?:human|person|angad|founder|someone|rep|consultant)|"
        r"real\s+(?:human|person)|live\s+(?:agent|person|human)|"
        r"human\s+(?:please|agent|consultant)|connect\s+me\s+(?:to|with)\s+(?:angad|a\s+human|someone)|"
        r"call\s+me\s+instead|get\s+angad|direct\s+with\s+angad)\b"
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
    """Deterministic escalation check for explicit human/Angad requests or frustrated users."""
    if not text:
        return None
    for pattern in _HUMAN_REQUEST_PATTERNS:
        if pattern.search(text):
            return (
                "CUSTOMER_REQUESTED_HUMAN",
                "Client explicitly asked to speak directly with Angad or a human consultant.",
            )
    for pattern in _FRUSTRATED_PATTERNS:
        if pattern.search(text):
            return (
                "CUSTOMER_FRUSTRATED",
                "Client expressed frustration; escalated directly to Angad.",
            )
    return None


def classify_client_type_deterministic(text: str) -> tuple[Optional[str], Optional[int]]:
    """Fast-path deterministic classification of individual (<=10 users) vs organization (>10 users)."""
    cleaned = (text or "").strip()
    lower = cleaned.lower()

    # Explicit inequality phrasing
    if re.search(r"(?:<=|=<|under|less\s+than|at\s+most|up\s+to|below)\s*10\b", lower):
        return "individual", 5
    if re.search(r"(?:>=|=>|>|over|more\s+than|above|plus|\+)\s*10\b|\b10\+", lower):
        return "organization", 25

    # Extract explicit headcount / user count numbers
    num_match = re.search(
        r"\b(\d{1,5})\s*(?:\+?\s*)?(?:users?|people|employees?|staff|seats?|members?|team|of\s+us)\b",
        lower,
    )
    if not num_match:
        num_match = re.search(r"\b(?:team\s+of|about|around|roughly|~)\s*(\d{1,5})\b", lower)
    if not num_match and re.fullmatch(r"\d{1,5}", cleaned):
        num_match = re.fullmatch(r"(\d{1,5})", cleaned)

    if num_match:
        count = int(num_match.group(1))
        if count >= 1:
            return ("individual" if count <= 10 else "organization"), count

    # Keyword-only cues when no number given
    if re.search(r"\b(?:just\s+me|solo|freelancer|solopreneur|individual|myself|only\s+me|one\s+person)\b", lower):
        return "individual", 1
    if re.search(r"\b(?:enterprise|organization|organisation|company|corporate|mid-market)\b", lower) and not re.search(
        r"\b(?:small\s+business|individual|solo)\b", lower
    ):
        return "organization", None

    return None, None


def parse_use_case_selection(text: str, candidate_ids: list[str]) -> Optional[list[str]]:
    """Parse numbered or keyword use-case selections during USE_CASE_SELECTION."""
    if not candidate_ids:
        return None
    lower = (text or "").strip().lower()
    if re.search(r"\b(?:all|confirm|confirmed|looks\s+good|yes|approve|approved|keep\s+all|go\s+ahead)\b", lower):
        return list(candidate_ids)

    nums = [int(m) for m in re.findall(r"\b(\d{1,2})\b", lower)]
    picked: list[str] = []
    for n in nums:
        if 1 <= n <= len(candidate_ids):
            uc_id = candidate_ids[n - 1]
            if uc_id not in picked:
                picked.append(uc_id)
    if picked:
        return picked
    return None


def parse_monthly_volume_int(raw: Any, default: int = 2000) -> int:
    """Convert form or SMS volume strings ('5k', '15,000', 'medium', '2500') into an integer."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(100, raw)
    s = str(raw or "").strip().lower().replace(",", "")
    k_match = re.search(r"(\d+(?:\.\d+)?)\s*k\b", s)
    if k_match:
        return max(100, int(float(k_match.group(1)) * 1000))
    m_match = re.search(r"(\d+(?:\.\d+)?)\s*m\b", s)
    if m_match:
        return max(100, int(float(m_match.group(1)) * 1_000_000))
    num_match = re.search(r"\b(\d{2,7})\b", s)
    if num_match:
        return max(100, int(num_match.group(1)))
    if "enterprise" in s or "very high" in s:
        return 150000
    if "high" in s:
        return 50000
    if "medium" in s or "moderate" in s:
        return 10000
    if "low" in s or "small" in s:
        return 1000
    return default

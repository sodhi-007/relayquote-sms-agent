"""Meta WhatsApp Cloud API channel: webhook verification, signatures, payload parsing and replies.

The conversation engine is channel-agnostic. This module only translates between Meta's webhook /
Graph API shapes and the shared `process_inbound_sms()` pipeline, so WhatsApp users get exactly the
same LLM-backed intake, forms and deterministic quotes as the Twilio and web chat channels.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from app.config import Settings, get_settings
from app.llm_client import get_http_client
from app.intake_docs import MAX_FILE_BYTES, UnsupportedDocument
from app.rules import BSUID_IDENTITY_PREFIX, get_logger, normalize_phone
from app.schemas import InboundMedia

logger = get_logger("angad_ai.whatsapp")

GRAPH_BASE_URL = "https://graph.facebook.com"
# Prefix stored (encrypted) in conversations.phone_encrypted so proactive sends know the channel.
META_ROUTE_PREFIX = "meta-wa:"
MAX_TEXT_CHARS = 4096
MAX_CAPTION_CHARS = 1024
MAX_INTERACTIVE_BODY_CHARS = 1024
_MAX_MESSAGE_ID_CHARS = 128  # messages.message_sid column width


@dataclass(frozen=True)
class InboundWhatsAppMessage:
    """One user-sent WhatsApp message, normalized for the shared intake pipeline."""

    message_id: str
    identity: str  # conversation key: "+15145550199" or "bsuid:US.1349..."
    recipient: str  # reply address: "+15145550199" (Graph `to`) or "US.1349..." (Graph `recipient`)
    body: str  # typed text, button title, or a file's caption ("" when a file has none)
    media: Optional[InboundMedia] = None


class MediaUnavailable(Exception):
    """Meta no longer has the file (expired or invalid media ID). Retrying won't help."""


def verify_meta_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    """Validate X-Hub-Signature-256 (HMAC-SHA256 of the raw POST body keyed by the App Secret)."""
    secret = (app_secret or "").strip()
    header = (signature_header or "").strip()
    if not secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("utf-8"), header[len("sha256=") :].encode("utf-8"))


def verify_subscription(
    mode: Optional[str],
    verify_token: Optional[str],
    challenge: Optional[str],
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Return hub.challenge when Meta's GET verification handshake is valid, else None."""
    cfg = settings or get_settings()
    expected = cfg.whatsapp_verify_token.strip()
    if mode != "subscribe" or not expected or not verify_token or challenge is None:
        return None
    if not hmac.compare_digest(verify_token.encode("utf-8"), expected.encode("utf-8")):
        return None
    return challenge


def _safe_message_id(raw_id: str) -> str:
    if len(raw_id) <= _MAX_MESSAGE_ID_CHARS:
        return raw_id
    return f"WA-{hashlib.sha256(raw_id.encode('utf-8')).hexdigest()}"


def _message_media(message: dict[str, Any]) -> Optional[InboundMedia]:
    """Files and photos are read later by a background job; only Meta's media ID is kept here."""
    kind = message.get("type")
    if kind not in {"document", "image"}:
        return None
    info = message.get(kind) or {}
    media_id = str(info.get("id") or "").strip()
    if not media_id:
        return None
    return InboundMedia(
        kind=kind,
        media_id=media_id[:200],
        mime_type=str(info.get("mime_type") or "")[:200],
        filename=str(info.get("filename") or "")[:240],
    )


def _message_text(message: dict[str, Any]) -> Optional[str]:
    """Extract user-typed text, including taps on quick-reply / interactive buttons."""
    kind = message.get("type")
    if kind == "text":
        return (message.get("text") or {}).get("body")
    if kind == "button":
        return (message.get("button") or {}).get("text")
    if kind == "interactive":
        interactive = message.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        return reply.get("title")
    return None


def parse_inbound_messages(
    payload: Any, settings: Optional[Settings] = None
) -> list[InboundWhatsAppMessage]:
    """Extract user messages from a webhook payload, ignoring delivery/read status callbacks."""
    cfg = settings or get_settings()
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return []

    configured_number_id = cfg.whatsapp_phone_number_id.strip()
    parsed: list[InboundWhatsAppMessage] = []
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            if str(metadata.get("phone_number_id") or "") != configured_number_id:
                # Another number on the same Meta app; never answer on its behalf.
                logger.info(
                    "Ignored WhatsApp webhook for a different business phone number",
                    extra={"event": "whatsapp_foreign_number", "llm_called": False},
                )
                continue

            contacts = [c for c in value.get("contacts") or [] if isinstance(c, dict)]
            for message in value.get("messages") or []:
                if not isinstance(message, dict) or not message.get("id"):
                    continue
                media = _message_media(message)
                body = _message_text(message)
                if media is not None:
                    caption = (message.get(media.kind) or {}).get("caption")
                    body = str(caption or "")
                elif body is None or not body.strip():
                    logger.info(
                        "Ignored unsupported WhatsApp message type",
                        extra={
                            "event": "whatsapp_unsupported_type",
                            "detail": str(message.get("type") or "unknown"),
                            "llm_called": False,
                        },
                    )
                    continue

                phone_digits = str(message.get("from") or "").strip()
                bsuid = str(message.get("from_user_id") or "").strip()
                if not bsuid and len(contacts) == 1:
                    bsuid = str(contacts[0].get("user_id") or "").strip()

                if phone_digits:
                    e164 = normalize_phone(phone_digits)
                    identity, recipient = e164, e164
                elif bsuid:
                    # Users with a WhatsApp username may hide their phone number.
                    identity, recipient = f"{BSUID_IDENTITY_PREFIX}{bsuid}", bsuid
                else:
                    continue

                parsed.append(
                    InboundWhatsAppMessage(
                        message_id=_safe_message_id(str(message["id"])),
                        identity=identity,
                        recipient=recipient,
                        body=body or "",
                        media=media,
                    )
                )
    return parsed


def _post_message(recipient: str, payload: dict[str, Any], cfg: Settings) -> Optional[str]:
    """POST one message to the Graph API. Returns the wamid, or None (logged) on failure."""
    if not cfg.whatsapp_cloud_enabled or not recipient:
        return None
    url = (
        f"{GRAPH_BASE_URL}/{cfg.whatsapp_graph_api_version.strip()}/"
        f"{cfg.whatsapp_phone_number_id.strip()}/messages"
    )
    body: dict[str, Any] = {"messaging_product": "whatsapp", "recipient_type": "individual", **payload}
    # Phone numbers go in `to`; business-scoped user IDs (e.g. "US.1349...") go in `recipient`.
    body["to" if recipient.startswith("+") else "recipient"] = recipient

    try:
        response = get_http_client().post(url, json=body, headers=_graph_headers(cfg), timeout=10.0)
    except httpx.HTTPError as exc:
        logger.warning(
            "WhatsApp Cloud API request failed",
            extra={"event": "whatsapp_send_failed", "detail": type(exc).__name__, "llm_called": False},
        )
        return None

    if response.status_code >= 400:
        error_code: Any = "unknown"
        try:
            error_code = (response.json().get("error") or {}).get("code", "unknown")
        except ValueError:
            pass
        # e.g. 131030 = recipient not in the test number's allowed list; 190 = expired access token.
        logger.warning(
            "WhatsApp Cloud API rejected outbound message",
            extra={
                "event": "whatsapp_send_failed",
                "detail": f"type={payload.get('type')} http={response.status_code} meta_error_code={error_code}",
                "llm_called": False,
            },
        )
        return None

    try:
        messages = response.json().get("messages") or []
        wamid = str(messages[0].get("id")) if messages else ""
    except (ValueError, AttributeError, IndexError):
        wamid = ""
    return _safe_message_id(wamid) if wamid else f"WA-OUT-{uuid.uuid4().hex}"


def send_whatsapp_text(
    recipient: str, body: str, settings: Optional[Settings] = None
) -> Optional[str]:
    """Send a free-form text (valid inside the 24h customer service window). Returns the wamid."""
    cfg = settings or get_settings()
    if not body:
        return None
    text = body[:MAX_TEXT_CHARS]
    payload = {
        "type": "text",
        "text": {"body": text, "preview_url": "http://" in text or "https://" in text},
    }
    return _post_message(recipient, payload, cfg)


def send_whatsapp_document(
    recipient: str,
    link: str,
    filename: str,
    caption: str = "",
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Send a file by public HTTPS link (Meta downloads it). Returns the wamid."""
    cfg = settings or get_settings()
    if not link.startswith("https://"):
        return None  # Meta can only fetch public HTTPS links
    document: dict[str, Any] = {"link": link, "filename": filename[:240]}
    if caption:
        document["caption"] = caption[:MAX_CAPTION_CHARS]
    return _post_message(recipient, {"type": "document", "document": document}, cfg)


def send_whatsapp_buttons(
    recipient: str,
    body: str,
    buttons: list[tuple[str, str]],
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Send up to 3 reply buttons as (id, title) pairs. A tap comes back as the title text."""
    cfg = settings or get_settings()
    payload = {
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body[:MAX_INTERACTIVE_BODY_CHARS]},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": bid[:256], "title": title[:20]}}
                    for bid, title in buttons[:3]
                ]
            },
        },
    }
    return _post_message(recipient, payload, cfg)


def send_whatsapp_template(
    recipient: str,
    name: str,
    params: list[str],
    language: str = "en",
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Send an approved message template (needed outside the 24 h window). Returns the wamid."""
    cfg = settings or get_settings()
    if not name:
        return None
    # Template variables may not contain newlines or tabs, or more than 4 spaces in a row.
    clean = [re.sub(r"\s+", " ", p).strip()[:MAX_TEXT_CHARS] for p in params]
    template: dict[str, Any] = {"name": name, "language": {"code": language or "en"}}
    if clean:
        template["components"] = [
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in clean]}
        ]
    return _post_message(recipient, {"type": "template", "template": template}, cfg)


def _graph_headers(cfg: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.whatsapp_access_token.strip()}"}


def download_media(media_id: str, settings: Optional[Settings] = None) -> tuple[bytes, str]:
    """Fetch a file a user sent. Returns (bytes, mime_type).

    Raises MediaUnavailable when Meta rejects the media ID (retrying won't help),
    UnsupportedDocument('too_large') for files over 10 MB, and httpx errors for transient
    network or server problems so the worker retries.
    """
    cfg = settings or get_settings()
    if not media_id:
        raise MediaUnavailable("empty media id")
    client = get_http_client()
    meta_url = f"{GRAPH_BASE_URL}/{cfg.whatsapp_graph_api_version.strip()}/{media_id}"
    info_resp = client.get(meta_url, headers=_graph_headers(cfg), timeout=15.0)
    if 400 <= info_resp.status_code < 500:
        raise MediaUnavailable(f"media lookup http={info_resp.status_code}")
    info_resp.raise_for_status()
    info = info_resp.json()
    if int(info.get("file_size") or 0) > MAX_FILE_BYTES:
        raise UnsupportedDocument("too_large")
    file_url = str(info.get("url") or "")
    if not file_url.startswith("https://"):
        raise MediaUnavailable("no download url")

    file_resp = client.get(file_url, headers=_graph_headers(cfg), timeout=30.0)
    if 400 <= file_resp.status_code < 500:
        raise MediaUnavailable(f"media download http={file_resp.status_code}")
    file_resp.raise_for_status()
    data = file_resp.content
    if len(data) > MAX_FILE_BYTES:
        raise UnsupportedDocument("too_large")
    return data, str(info.get("mime_type") or file_resp.headers.get("content-type") or "")

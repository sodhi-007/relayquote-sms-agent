"""Limits on the public web chat, so strangers cannot run up the OpenAI bill.

Two in-memory limits (the app runs as one instance, so no shared store is needed; a restart
resets them, which is fine for a safety net):

- messages per visitor (IP address) in a sliding 10-minute window;
- new chats per day across the whole site, because each chat can end in an AI proposal.

A request with a valid DEV_API_KEY (evals, scripts) skips both. 0 turns a limit off.
"""

from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException, Request

from app.config import Settings

WINDOW_SECONDS = 600
_MAX_TRACKED_VISITORS = 5000

_lock = threading.Lock()
_hits: dict[str, deque[float]] = defaultdict(deque)
_chats_day: Optional[str] = None
_chats_today: set[str] = set()


def reset_chat_limits() -> None:
    """Forget every count (tests)."""
    global _chats_day
    with _lock:
        _hits.clear()
        _chats_today.clear()
        _chats_day = None


def client_ip(request: Request) -> str:
    """The visitor's address. Behind Azure's front end the real one is the last X-Forwarded-For
    entry (earlier entries can be typed by the client); Azure may append a port."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        last = forwarded.split(",")[-1].strip()
        if last.count(":") == 1:  # IPv4 with a port
            last = last.split(":")[0]
        if last:
            return last
    return request.client.host if request.client else "unknown"


def _trusted(request: Request, settings: Settings) -> bool:
    key = settings.dev_api_key
    supplied = request.headers.get("X-Api-Key", "")
    return bool(key) and hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8"))


def check_chat_limits(request: Request, chat_id: str, settings: Settings, now: Optional[float] = None) -> None:
    """Raise 429 when this visitor or the site is over its limit; otherwise count the message."""
    global _chats_day
    if _trusted(request, settings):
        return
    now = time.time() if now is None else now
    ip = client_ip(request)
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    with _lock:
        per_ip = settings.chat_messages_per_10min
        hits = _hits[ip]
        while hits and hits[0] <= now - WINDOW_SECONDS:
            hits.popleft()
        if per_ip and len(hits) >= per_ip:
            raise HTTPException(status_code=429, detail="Too many messages. Please wait a few minutes.")

        if _chats_day != day:
            _chats_day = day
            _chats_today.clear()
        per_day = settings.chat_new_chats_per_day
        if per_day and chat_id not in _chats_today and len(_chats_today) >= per_day:
            raise HTTPException(status_code=429, detail="The assistant is busy today. Please try again tomorrow.")

        hits.append(now)
        _chats_today.add(chat_id)
        if len(_hits) > _MAX_TRACKED_VISITORS:  # drop visitors with nothing left in the window
            for stale in [k for k, v in _hits.items() if not v or v[-1] <= now - WINDOW_SECONDS]:
                del _hits[stale]

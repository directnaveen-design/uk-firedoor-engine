"""Telegram webhook security primitives shared by the FastAPI integration."""
from __future__ import annotations
import hmac
import os
import time
from collections import defaultdict, deque

_RATE_BUCKETS: dict[str, deque] = defaultdict(deque)

def valid_webhook_secret(received: str | None, expected: str | None = None) -> bool:
    expected = (expected if expected is not None else os.getenv("TELEGRAM_WEBHOOK_SECRET", "")).strip()
    return bool(expected and received and hmac.compare_digest(received.strip(), expected))

def owner_chat_allowed(chat_id: str | None, owner_id: str | None = None) -> bool:
    owner_id = (owner_id if owner_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
    return bool(owner_id and chat_id and hmac.compare_digest(str(chat_id), owner_id))

def rate_limit_allowed(chat_id: str, *, limit: int = 20, window_seconds: int = 60, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    bucket = _RATE_BUCKETS[str(chat_id)]
    while bucket and now - bucket[0] >= window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True

def writes_enabled() -> bool:
    return os.getenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "false").strip().lower() in {"true", "1", "yes"}

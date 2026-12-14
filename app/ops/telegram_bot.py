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


async def claim_telegram_update(client, supabase_url: str, headers: dict, update_id) -> bool:
    """Atomically claim a Telegram update ID; false means PostgREST ignored a duplicate."""
    if isinstance(update_id, bool):
        raise ValueError("Telegram update_id must be an integer")
    update_id = int(update_id)
    if update_id < 0:
        raise ValueError("Telegram update_id cannot be negative")
    response = await client.post(
        f"{supabase_url.rstrip('/')}/rest/v1/telegram_updates_seen",
        headers=headers,
        json={"update_id": update_id},
        timeout=5.0,
    )
    response.raise_for_status()
    rows = response.json()
    # PostgREST returns the inserted row(s) with return=representation; an empty
    # list means ON CONFLICT DO NOTHING ignored this duplicate. Unknown shapes fail closed.
    return isinstance(rows, list) and bool(rows)

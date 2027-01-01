"""Timestamp-bound HMAC request authentication and replay-window validation."""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock

from app.engine.webhook_secret import assess_webhook_secret, secrets_match


# Process-local replay cache; persistent job-level dedupe lives in delivered_jobs.
_REPLAY_TTL_SECONDS = 300
_REPLAY_CACHE_MAX = 4096
_REPLAY_CACHE: OrderedDict[str, float] = OrderedDict()
_REPLAY_LOCK = Lock()

def _claim_signature(signature_key: str, now: float) -> bool:
    """Atomically claim a signed request once within the five-minute TTL."""
    with _REPLAY_LOCK:
        expired = [key for key, seen_at in _REPLAY_CACHE.items()
                   if now - seen_at >= _REPLAY_TTL_SECONDS]
        for key in expired:
            _REPLAY_CACHE.pop(key, None)
        if signature_key in _REPLAY_CACHE:
            return False
        while len(_REPLAY_CACHE) >= _REPLAY_CACHE_MAX:
            _REPLAY_CACHE.popitem(last=False)
        _REPLAY_CACHE[signature_key] = now
        return True

def _clear_replay_cache() -> None:
    """Clear process-local replay state for isolated tests only."""
    with _REPLAY_LOCK:
        _REPLAY_CACHE.clear()
@dataclass(frozen=True)
class ReplayAuthResult:
    authenticated: bool
    legacy: bool = False
    reason: str = "unauthorized"


def verify_request(*, raw_body: bytes, timestamp: str | None, signature: str | None,
                   secret: str, legacy_secret: str | None = None,
                   strict: bool | None = None, now: float | None = None) -> ReplayAuthResult:
    """Verify HMAC-SHA256(timestamp + '.' + raw body); legacy only when opted out."""
    env_strict = os.getenv("HMAC_REPLAY_STRICT")
    if strict is not None:
        strict_mode = strict
    elif env_strict is not None:
        strict_mode = env_strict.strip().lower() in {"1", "true", "yes"}
    else:
        strict_mode = (
            os.getenv("RAILWAY_ENVIRONMENT", "").strip().lower() == "production"
            or os.getenv("ENVIRONMENT", "").strip().lower() in {"prod", "production"}
            or os.getenv("ENV", "").strip().lower() in {"prod", "production"}
            or os.getenv("RENDER", "").strip().lower() == "true"
        )
    if strict_mode:
        # A strict deployment must never authenticate with a weak/placeholder secret.
        for candidate in (secret, legacy_secret):
            if not candidate:
                continue
            acceptable, secret_reason = assess_webhook_secret(candidate)
            if not acceptable:
                return ReplayAuthResult(False, reason=f"weak_secret:{secret_reason}")
    if not timestamp:
        if strict_mode or not legacy_secret:
            return ReplayAuthResult(False, reason="timestamp_required")
        if signature:
            return ReplayAuthResult(False, reason="timestamp_required")
        ok = secrets_match(legacy_secret, secret)
        return ReplayAuthResult(ok, legacy=ok, reason="legacy" if ok else "invalid_secret")
    if not isinstance(timestamp, str) or not timestamp.isascii() or not timestamp.isdigit():
        return ReplayAuthResult(False, reason="invalid_timestamp")
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError, OverflowError):
        return ReplayAuthResult(False, reason="invalid_timestamp")
    current = time.time() if now is None else float(now)
    if current - stamp > 300 or stamp - current > 60:
        return ReplayAuthResult(False, reason="timestamp_outside_window")
    if not secret or not signature:
        return ReplayAuthResult(False, reason="missing_signature")
    supplied = signature.strip().lower()
    if supplied.startswith("sha256="):
        supplied = supplied[7:]
    expected = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + raw_body,
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        return ReplayAuthResult(False, reason="invalid_signature")
    replay_key = hashlib.sha256(secret.encode("utf-8") + b"\0" + supplied.encode("ascii")).hexdigest()
    if not _claim_signature(replay_key, current):
        return ReplayAuthResult(False, reason="replayed_signature")
    return ReplayAuthResult(True, reason="hmac")


def sign_request(raw_body: bytes, timestamp: str, secret: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode("ascii") + b"." + raw_body,
                    hashlib.sha256).hexdigest()

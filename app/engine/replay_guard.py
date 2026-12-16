"""Timestamp-bound HMAC request authentication and replay-window validation."""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class ReplayAuthResult:
    authenticated: bool
    legacy: bool = False
    reason: str = "unauthorized"


def verify_request(*, raw_body: bytes, timestamp: str | None, signature: str | None,
                   secret: str, legacy_secret: str | None = None,
                   strict: bool | None = None, now: float | None = None) -> ReplayAuthResult:
    """Verify HMAC-SHA256(timestamp + '.' + raw body); legacy only when opted out."""
    strict_mode = (os.getenv("HMAC_REPLAY_STRICT", "false").strip().lower() in {"1", "true", "yes"}) if strict is None else strict
    if not timestamp:
        if strict_mode or not legacy_secret:
            return ReplayAuthResult(False, reason="timestamp_required")
        if signature:
            return ReplayAuthResult(False, reason="timestamp_required")
        ok = bool(secret and hmac.compare_digest(str(legacy_secret), str(secret)))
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
    return ReplayAuthResult(True, reason="hmac")


def sign_request(raw_body: bytes, timestamp: str, secret: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode("ascii") + b"." + raw_body,
                    hashlib.sha256).hexdigest()

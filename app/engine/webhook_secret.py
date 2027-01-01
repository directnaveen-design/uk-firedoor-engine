"""Shared webhook-secret strength policy (P1-11).

Both the FastAPI startup guard (``main.validate_runtime_config``) and the
timestamp/HMAC guard (``app.engine.replay_guard.verify_request``) must agree on
what counts as an acceptable secret, otherwise a deployment can boot with a
secret one of the two paths silently accepts.
"""
from __future__ import annotations

import hmac

MIN_SECRET_LENGTH = 32
MIN_DISTINCT_CHARS = 12

# Fragments seen in committed .env examples, docs and copy-paste snippets.
PLACEHOLDER_FRAGMENTS = (
    "changeme",
    "change-me",
    "change_me",
    "placeholder",
    "dummy",
    "example",
    "sample",
    "your-secret",
    "yoursecret",
    "insert-secret",
    "todo",
    "fixme",
    "test-secret",
    "password",
    "secret123",
    "s3cr3t",
    "not-a-secret",
)


def assess_webhook_secret(secret: str | None, *, min_length: int = MIN_SECRET_LENGTH) -> tuple[bool, str]:
    """Return ``(acceptable, reason)`` for a webhook secret; fail closed when unsure."""
    value = str(secret or "")
    if not value:
        return False, "missing_secret"
    if value != value.strip():
        return False, "blank_secret"
    if len(value) < min_length:
        return False, "short_secret"
    lowered = value.casefold()
    for fragment in PLACEHOLDER_FRAGMENTS:
        if fragment in lowered:
            return False, "placeholder_secret"
    if len(set(value)) < MIN_DISTINCT_CHARS:
        return False, "repeated_char_secret"
    return True, "ok"


def secrets_match(supplied: str | None, expected: str | None) -> bool:
    """Constant-time comparison that never raises on ``None`` or non-ASCII input."""
    left = str(supplied or "").encode("utf-8", "replace")
    right = str(expected or "").encode("utf-8", "replace")
    if not left or not right:
        return False
    return hmac.compare_digest(left, right)

"""Canonical HOLD records and idempotency keys for every early-exit HOLD (P1-03).

The builders here are pure: ``main.finalize_hold_job`` owns the database write and
the single admin-triage callback so that all early HOLD paths behave identically.
"""
from __future__ import annotations

import hashlib
from typing import Any, Iterable, Mapping

from app.engine.release_contract import (
    DRAFT_ADMIN,
    RELEASE_HOLD,
    RELEASE_QUOTE_BLOCKED,
    RELEASE_READY,
)

# Release states that must never reach the client draft path.
HOLD_RELEASE_STATES = frozenset({
    "HOLD",
    "QUOTE_BLOCKED",
    "HOLD_TIER_B_MANUAL",
    "HOLD_MISSING_ATTACHMENT",
    "HOLD_MALFORMED_ATTACHMENT_META",
    "HOLD_PAGE_LIMIT",
    "HOLD_EXTRACTION_INCOMPLETE",
    "HOLD_OCR_REVIEW",
    "HOLD_NO_RATE",
    "HOLD_REVISION_REJECTED",
    "HOLD_UNSUPPORTED_FORMAT",
    "HOLD_PARSE_FAILED",
    "HOLD_SECURITY_REJECTED",
    "HOLD_EMPTY_CENSUS",
})

HOLD_REASON_CODES: dict[str, str] = {
    "scanned_only": "HOLD_TIER_B_MANUAL",
    "revision_rejected": "HOLD_REVISION_REJECTED",
    "attachment_rejected": "HOLD_MISSING_ATTACHMENT",
    "page_cap": "HOLD_PAGE_LIMIT",
    "unsupported_format": "HOLD_UNSUPPORTED_FORMAT",
    "parse_failure": "HOLD_PARSE_FAILED",
    "security_failure": "HOLD_SECURITY_REJECTED",
    "empty_census": "HOLD_EMPTY_CENSUS",
}


def canonical_hold_state(release_state: str | None, *, quote_blocked: bool = False) -> str:
    """Normalise any hold-ish label to a canonical, upper-case release state."""
    state = str(release_state or "").strip().upper()
    if state in {RELEASE_READY, ""}:
        return RELEASE_QUOTE_BLOCKED if quote_blocked else RELEASE_HOLD
    return state


def is_hold_state(release_state: str | None) -> bool:
    state = str(release_state or "").strip().upper()
    return bool(state) and state != RELEASE_READY and state != "NO_REMEDIALS_REQUIRED"


def blocker_codes(reasons: Iterable[Any] | None) -> list[str]:
    """Extract leading CODE tokens from free-text review reasons (audit friendly)."""
    codes: list[str] = []
    for reason in reasons or []:
        text = str(reason or "").strip()
        if not text:
            continue
        head = text.split(":", 1)[0].strip().upper()
        token = head.split()[0] if head else ""
        if len(token) >= 4 and token.replace("_", "").isalnum():
            codes.append(token)
    return list(dict.fromkeys(codes))


def build_hold_status_record(
    *,
    release_state: str,
    error_message: str,
    reasons: Iterable[str] | None = None,
    counters: Mapping[str, Any] | None = None,
    status: str = "completed",
    delivery_status: str = "held",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Canonical ``compliance_jobs`` HOLD transition shared by every early exit."""
    record: dict[str, Any] = {
        "status": status,
        "delivery_status": delivery_status,
        "release_state": canonical_hold_state(release_state, quote_blocked=True),
        "quote_blocked": True,
        "needs_review": True,
        "error_message": str(error_message or "")[:500],
    }
    if counters:
        record.update({key: value for key, value in counters.items() if value is not None})
    reason_list = [str(r) for r in (reasons or []) if str(r or "").strip()]
    if reason_list:
        record["review_reasons"] = reason_list[:50]
    if extra:
        record.update(extra)
    return record


def build_hold_callback_payload(
    *,
    job_id: str,
    release_state: str,
    error_message: str,
    reasons: Iterable[str] | None = None,
    gmail_thread_id: str = "",
    sender_email: str = "",
    counters: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Canonical admin-triage callback body for an early HOLD exit."""
    reason_list = [str(r) for r in (reasons or []) if str(r or "").strip()]
    payload: dict[str, Any] = {
        "job_id": job_id,
        "event_type": "delivery_success",
        "status": "completed",
        "release_state": canonical_hold_state(release_state, quote_blocked=True),
        "quote_blocked": True,
        "needs_review": True,
        "delivery_status": "held",
        "draft_type": DRAFT_ADMIN,
        "include_internal_qs": False,
        "gmail_thread_id": gmail_thread_id,
        "sender_email": sender_email,
        "error": str(error_message or "")[:300],
        "reasons": reason_list[:50],
        "auto_send_enabled": False,
        "delivery_mode": "DRAFT_ONLY",
    }
    if counters:
        payload.update({key: value for key, value in counters.items() if value is not None})
    if extra:
        payload.update(extra)
    return payload


def hold_idempotency_key(job_id: str, release_state: str) -> str:
    """Stable key so a retried HOLD finalisation cannot create a second draft."""
    material = f"{job_id}|hold|{canonical_hold_state(release_state, quote_blocked=True)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()

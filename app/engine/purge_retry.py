"""Durable zero-retention purge state plus an authenticated retry helper (P1-08).

The raw survey object must be purged even when the download or the pipeline
raised, so purge accounting is persisted independently of
``raw_survey_downloaded``. Every attempt records status, attempt count, the last
error and the next retry time so operators can retry safely.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

PURGE_NOT_SCHEDULED = "not_scheduled"
PURGE_PURGED = "purged"
PURGE_ALREADY_PURGED = "already_purged"
PURGE_RETRY_SCHEDULED = "retry_scheduled"
PURGE_DISABLED = "disabled"
PURGE_BLOCKED = "blocked"

PURGE_MAX_ATTEMPTS = 5
PURGE_BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)
PURGE_ALERT_AFTER_ATTEMPTS = 3


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def purge_retry_delay_seconds(attempts: int) -> int:
    index = max(1, min(int(attempts or 1), len(PURGE_BACKOFF_SECONDS))) - 1
    return PURGE_BACKOFF_SECONDS[index]


def purge_alert_required(attempts: int) -> bool:
    return int(attempts or 0) >= PURGE_ALERT_AFTER_ATTEMPTS


def build_purge_success_state(
    *,
    already_purged: bool = False,
    attempts: int = 0,
    object_path: str | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "purge_status": PURGE_ALREADY_PURGED if already_purged else PURGE_PURGED,
        "purge_attempts": int(attempts or 0),
        "purge_last_error": None,
        "purge_next_retry_at": None,
    }
    if object_path:
        state["purge_object_path"] = object_path
    return state


def build_purge_failure_state(
    *,
    attempts: int,
    error: str,
    now: datetime | None = None,
    object_path: str | None = None,
) -> dict[str, Any]:
    attempts = max(1, int(attempts or 1))
    if attempts >= PURGE_MAX_ATTEMPTS:
        next_retry = None
        status = PURGE_BLOCKED
    else:
        next_retry = (_now(now) + timedelta(seconds=purge_retry_delay_seconds(attempts))).isoformat()
        status = PURGE_RETRY_SCHEDULED
    state: dict[str, Any] = {
        "purge_status": status,
        "purge_attempts": attempts,
        "purge_last_error": str(error or "purge_failed")[:300],
        "purge_next_retry_at": next_retry,
    }
    if object_path:
        state["purge_object_path"] = object_path
    return state


def build_purge_skipped_state(*, reason: str) -> dict[str, Any]:
    return {
        "purge_status": PURGE_DISABLED,
        "purge_last_error": str(reason or "disabled")[:300],
        "purge_next_retry_at": None,
    }


def _config(base_url: str | None = None, api_key: str | None = None) -> tuple[str, str]:
    base = (base_url if base_url is not None else os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (api_key if api_key is not None else os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    return base, key


def _headers(key: str, content_type: str = "application/json") -> dict[str, str]:
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


async def persist_purge_state(
    client: httpx.AsyncClient,
    job_id: str,
    state: dict[str, Any],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> bool:
    """Write durable purge accounting; failures never break the caller."""
    base, key = _config(base_url, api_key)
    clean_job_id = str(job_id or "").strip()
    if not base or not key or not clean_job_id or clean_job_id == "unknown" or not state:
        return False
    if not callable(getattr(client, "patch", None)):
        return False
    try:
        response = await client.patch(
            f"{base}/rest/v1/compliance_jobs",
            params={"job_id": f"eq.{clean_job_id}"},
            headers=_headers(key),
            json=dict(state),
            timeout=15.0,
        )
        response.raise_for_status()
        return True
    except Exception:  # noqa: BLE001 - purge accounting is best effort
        return False


async def fetch_purge_state(
    client: httpx.AsyncClient,
    job_id: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any] | None:
    base, key = _config(base_url, api_key)
    if not base or not key:
        return None
    response = await client.get(
        f"{base}/rest/v1/compliance_jobs",
        params={
            "job_id": f"eq.{job_id}",
            "select": "job_id,status,purge_status,purge_attempts,purge_last_error,purge_next_retry_at,purge_object_path",
            "limit": "1",
        },
        headers=_headers(key),
        timeout=15.0,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        return None
    return rows[0]


async def retry_purge_for_job(
    job_id: str,
    *,
    client: httpx.AsyncClient | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Delete the raw survey object again and persist the outcome.

    Returns a state dict; raises ``LookupError`` when the job is unknown and
    ``RuntimeError`` when the object path was never recorded.
    """
    base, key = _config(base_url, api_key)
    if not base or not key:
        raise RuntimeError("Database configuration unavailable")
    own_client = client is None
    http = client or httpx.AsyncClient(follow_redirects=False)
    try:
        row = await fetch_purge_state(http, job_id, base_url=base, api_key=key)
        if row is None:
            raise LookupError("job_not_found")
        object_path = str(row.get("purge_object_path") or "").strip()
        if not object_path:
            raise RuntimeError("purge_object_path_not_recorded")
        attempts = int(row.get("purge_attempts") or 0) + 1
        try:
            response = await http.delete(
                f"{base}/storage/v1/object/raw-surveys/{object_path}",
                headers=_headers(key, content_type=""),
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            state = build_purge_failure_state(
                attempts=attempts, error=f"transport:{type(exc).__name__}", object_path=object_path
            )
        else:
            if response.status_code in {200, 204}:
                state = build_purge_success_state(attempts=attempts, object_path=object_path)
            elif response.status_code == 404:
                state = build_purge_success_state(
                    already_purged=True, attempts=attempts, object_path=object_path
                )
            else:
                state = build_purge_failure_state(
                    attempts=attempts,
                    error=f"http_{response.status_code}",
                    object_path=object_path,
                )
        await persist_purge_state(http, job_id, state, base_url=base, api_key=key)
        return {"job_id": job_id, **state}
    finally:
        if own_client:
            await http.aclose()

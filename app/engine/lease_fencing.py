"""Lease-owner fencing on the existing ``public.job_leases`` table (P1-14).

The table and its RPCs (``acquire_lease``, ``heartbeat_lease``,
``reclaim_stale_leases``) already exist; this module adds no second lease table.
A monotonic ``fencing_generation`` (bumped by a trigger whenever the owning
worker changes) lets a worker prove it is still the owner before every state
write or callback dispatch.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass

import httpx

logger = logging.getLogger("fdest.lease")

LEASE_TTL_SECONDS = 180


class LeaseLostError(RuntimeError):
    """Raised when a worker may no longer mutate a job it thinks it owns."""


@dataclass(frozen=True)
class LeaseFence:
    job_id: str
    worker_id: str
    fencing_generation: int | None = None


_ACTIVE: dict[str, LeaseFence] = {}
_GENERATION_SUPPORTED = True


def new_worker_id(job_id: str) -> str:
    return f"{job_id}:{os.getpid()}:{uuid.uuid4().hex[:12]}"


def bind_fence(fence: LeaseFence) -> LeaseFence:
    _ACTIVE[fence.job_id] = fence
    return fence


def clear_fence(job_id: str) -> None:
    _ACTIVE.pop(job_id, None)


def current_fence(job_id: str) -> LeaseFence | None:
    return _ACTIVE.get(job_id)


def _reset_fencing_state() -> None:
    """Clear process-local fencing state (isolated tests only)."""
    global _GENERATION_SUPPORTED
    _ACTIVE.clear()
    _GENERATION_SUPPORTED = True


def _config(base_url: str | None, api_key: str | None) -> tuple[str, str]:
    base = (base_url if base_url is not None else os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (api_key if api_key is not None else os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    return base, key


def _headers(key: str) -> dict[str, str]:
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


async def _rpc(client: httpx.AsyncClient, base: str, key: str, function: str, payload: dict) -> object:
    response = await client.post(
        f"{base}/rest/v1/rpc/{function}", json=payload, headers=_headers(key), timeout=15.0
    )
    response.raise_for_status()
    return response.json()


async def _read_generation(
    client: httpx.AsyncClient, base: str, key: str, job_id: str
) -> int | None:
    """Read the current fencing generation, or ``None`` when the column is absent."""
    global _GENERATION_SUPPORTED
    if not _GENERATION_SUPPORTED:
        return None
    try:
        response = await client.get(
            f"{base}/rest/v1/job_leases",
            params={"job_id": f"eq.{job_id}", "select": "worker_id,fencing_generation"},
            headers=_headers(key),
            timeout=15.0,
        )
    except httpx.HTTPError as exc:
        logger.warning("lease generation read failed for job_id=%s (reason=%s)", job_id, type(exc).__name__)
        return None
    if response.status_code in {400, 404}:
        # Pre-migration projects have no fencing_generation column; fencing
        # degrades to worker/expiry ownership only until the migration is applied.
        _GENERATION_SUPPORTED = False
        return None
    try:
        response.raise_for_status()
        rows = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(rows, list) or not rows:
        return None
    raw = rows[0].get("fencing_generation")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def acquire_job_lease(
    client: httpx.AsyncClient,
    job_id: str,
    *,
    worker_id: str | None = None,
    ttl_seconds: int = LEASE_TTL_SECONDS,
    base_url: str | None = None,
    api_key: str | None = None,
) -> LeaseFence | None:
    """Acquire (or refresh) the job lease and bind a fencing token for this worker.

    Returns ``None`` when leasing infrastructure is unavailable (unconfigured
    project or missing RPC) so the caller can continue without fencing. Raises
    :class:`LeaseLostError` when another live worker holds the lease.
    """
    base, key = _config(base_url, api_key)
    if not base or not key:
        return None
    worker = worker_id or new_worker_id(job_id)
    try:
        granted = await _rpc(
            client,
            base,
            key,
            "acquire_lease",
            {"p_job_id": job_id, "p_worker_id": worker, "p_ttl_seconds": int(ttl_seconds)},
        )
    except Exception as exc:  # noqa: BLE001 - availability degrades to unfenced mode
        logger.warning("lease acquisition unavailable for job_id=%s (reason=%s)", job_id, type(exc).__name__)
        return None
    if granted is not True:
        raise LeaseLostError(f"lease_not_acquired:{job_id}")
    generation = await _read_generation(client, base, key, job_id)
    return bind_fence(LeaseFence(job_id=job_id, worker_id=worker, fencing_generation=generation))


async def assert_lease_owner(
    client: httpx.AsyncClient,
    job_id: str,
    *,
    stage: str = "",
    fence: LeaseFence | None = None,
    ttl_seconds: int = LEASE_TTL_SECONDS,
    base_url: str | None = None,
    api_key: str | None = None,
) -> bool:
    """Confirm this worker still owns the lease, else raise :class:`LeaseLostError`."""
    active = fence or current_fence(job_id)
    if active is None:
        return True
    base, key = _config(base_url, api_key)
    if not base or not key:
        return True
    try:
        beats = await _rpc(
            client,
            base,
            key,
            "heartbeat_lease",
            {"p_job_id": job_id, "p_worker_id": active.worker_id, "p_ttl_seconds": int(ttl_seconds)},
        )
    except Exception as exc:  # noqa: BLE001 - transport blips must not abort a live job
        logger.warning(
            "lease heartbeat unverified for job_id=%s stage=%s (reason=%s)",
            job_id,
            stage or "-",
            type(exc).__name__,
        )
        return True
    if beats is not True:
        raise LeaseLostError(f"lease_lost:{stage or 'unspecified'}:{job_id}")
    generation = await _read_generation(client, base, key, job_id)
    if generation is not None and active.fencing_generation is not None and generation != active.fencing_generation:
        raise LeaseLostError(
            f"lease_generation_superseded:{stage or 'unspecified'}:{job_id}"
        )
    return True

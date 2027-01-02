"""Authenticated internal Phase 3 maintenance and deterministic re-quote routes."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.engine.purge_retry import retry_purge_for_job
from app.engine.replay_guard import verify_request
from app.engine.review_clear import ReviewClearError, clear_review, server_secret_ready
from app.engine.rate_card import RateCardMetadataError, verify_rate_card_metadata
from app.engine.validation_requote import calculate_quote
from app.security.pii_scrubber import scrub

router = APIRouter()


def _secret() -> str:
    return (os.getenv("INTERNAL_WEBHOOK_SECRET") or os.getenv("WEBHOOK_SECRET") or "").strip()


def _legacy_secret() -> str:
    return (os.getenv("INTERNAL_WEBHOOK_SECRET") or os.getenv("WEBHOOK_SECRET") or "").strip()


async def require_internal_auth(request: Request, x_request_timestamp: str | None = Header(None, alias="X-Request-Timestamp"),
                                x_request_signature: str | None = Header(None, alias="X-Request-Signature"),
                                x_webhook_secret: str | None = Header(None, alias="X-Webhook-Secret")) -> None:
    raw = await request.body()
    result = verify_request(raw_body=raw, timestamp=x_request_timestamp, signature=x_request_signature,
                            secret=_secret(), legacy_secret=x_webhook_secret or "",
                            strict=None)
    if not result.authenticated:
        raise HTTPException(status_code=401, detail="Unauthorized")


class RequoteRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=100)
    customer_id: str = Field(min_length=1, max_length=100)
    canonical_payload: dict[str, Any]
    adjustments: dict[str, Any] = Field(default_factory=dict)


async def _supabase_get(path: str, params: dict[str, str]) -> list[dict]:
    base = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    if not base or not key:
        raise RuntimeError("Database configuration unavailable")
    async with httpx.AsyncClient(follow_redirects=False, timeout=15.0) as client:
        response = await client.get(f"{base}/rest/v1/{path}", params=params,
                                    headers={"apikey": key, "Authorization": f"Bearer {key}"})
        response.raise_for_status()
        rows = response.json()
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected database response")
    return rows


def _missing_optional_metadata_column(exc: httpx.HTTPStatusError) -> bool:
    response = exc.response
    if response.status_code != 400:
        return False
    body = (response.text or "").lower()
    return any(token in body for token in ("does not exist", "pgrst204", "42703", "could not find"))


async def _supabase_rpc(function_name: str, payload: dict[str, Any]) -> list[dict]:
    """Call a PostgREST RPC and fail closed on transport or response-shape errors."""
    if function_name not in {"reclaim_stale_leases"}:
        raise ValueError("Unsupported maintenance RPC")
    base = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    if not base or not key:
        raise RuntimeError("Database configuration unavailable")
    async with httpx.AsyncClient(follow_redirects=False, timeout=15.0) as client:
        response = await client.post(
            f"{base}/rest/v1/rpc/{function_name}", json=payload,
            headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        response.raise_for_status()
        rows = response.json()
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected RPC response")
    return rows


class PurgeRetryRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=100)


class ClearReviewRequest(BaseModel):
    actor: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)


@router.post("/api/v1/purge/retry")
async def purge_retry(payload: PurgeRetryRequest,
                      _auth: None = Depends(require_internal_auth)):
    """Re-attempt the zero-retention raw-survey purge for one job (P1-08)."""
    try:
        result = await retry_purge_for_job(payload.job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail="Purge retry not possible for this job") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Purge retry database error") from exc
    return scrub(result)


@router.post("/admin/jobs/{job_id}/clear-review")
async def clear_review_endpoint(job_id: str, payload: ClearReviewRequest,
                                _auth: None = Depends(require_internal_auth)):
    """Audited one-step QA hold clear for allowlisted review codes only."""
    secret = _secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Admin secret not configured")
    if not server_secret_ready(secret):
        raise HTTPException(status_code=503, detail="Admin secret failed the strength policy")
    try:
        result = await clear_review(job_id, actor=payload.actor, reason=payload.reason)
    except ReviewClearError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_body()) from exc
    return scrub(result)


@router.post("/api/v1/requote", dependencies=[])
async def requote(request: Request, payload: RequoteRequest,
                  _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    try:
        rows = await _supabase_get("compliance_jobs", {
            "job_id": f"eq.{payload.job_id}",
            "select": "job_id,customer_id,status,release_state,quote_blocked,needs_review,extracted_doors_json,delivery_status,overrun_approval_ref,qs_proof,output_pdf_sha256",
        })
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Job lookup unavailable") from exc
    if not rows:
        raise HTTPException(status_code=404, detail="Job not found")
    job = rows[0]
    if str(job.get("customer_id") or "") != payload.customer_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")
    if job.get("status") not in {"completed", "complete", "quoted"}:
        raise HTTPException(status_code=409, detail="Only completed canonical jobs can be re-quoted")
    saved_release_state = str(job.get("release_state") or "").strip().upper()
    if (
        job.get("quote_blocked") is True
        or job.get("needs_review") is True
        or saved_release_state in {"HOLD", "QUOTE_BLOCKED"}
        or (saved_release_state and saved_release_state not in {"READY", "NO_REMEDIALS_REQUIRED"})
    ):
        raise HTTPException(status_code=409, detail="Held or blocked jobs cannot be re-quoted")
    canonical = dict(payload.canonical_payload or {})
    # The supplied canonical must match the saved extraction; caller cannot replace survey facts.
    saved = job.get("extracted_doors_json")
    if saved is None or canonical.get("doors") != saved:
        raise HTTPException(status_code=409, detail="Canonical payload does not match saved extraction")
    # Preserve the pre-existing commercial approval and predraft-proof locks (Tests 8A and 13).
    if canonical.get("requires_overrun_approval") or canonical.get("overrun_hold"):
        approval = job.get("overrun_approval_ref")
        if not approval or canonical.get("overrun_approval_ref") != approval:
            raise HTTPException(status_code=409, detail="Test 8A overrun approval is required")
    if canonical.get("requires_qs_proof"):
        proof = job.get("qs_proof")
        pdf_hash = job.get("output_pdf_sha256")
        if not proof or not pdf_hash or canonical.get("qs_proof") != proof or canonical.get("output_pdf_sha256") != pdf_hash:
            raise HTTPException(status_code=409, detail="Test 13 QS proof and PDF hash are required")

    # Reload authoritative confirmed customer profile and rate cards server-side.
    try:
        profile_rows = await _supabase_get("contractor_profiles", {
            "customer_id": f"eq.{payload.customer_id}",
            "active": "eq.true",
            "confirmed_at": "not.is.null",
            "select": "customer_id,hourly_rate,material_markup,vat_rate,vat_treatment,vat_mode,site_fee,active,confirmed_at",
            "limit": "2",
        })
        rate_select = "customer_id,canonical_sku,match_aliases,description,unit,unit_material_rate_gbp,labour_minutes,pack_rule,pack_size,allow_zero_rate,rate_card_id,rate_card_version,rate_card_hash,active,confirmed_at"
        legacy_select = "customer_id,canonical_sku,match_aliases,description,unit,unit_material_rate_gbp,labour_minutes,pack_rule,pack_size,allow_zero_rate,active,confirmed_at"
        try:
            rate_rows = await _supabase_get("customer_rate_cards", {
                "customer_id": f"eq.{payload.customer_id}",
                "active": "eq.true",
                "confirmed_at": "not.is.null",
                "select": rate_select,
            })
        except httpx.HTTPStatusError as exc:
            if not _missing_optional_metadata_column(exc):
                raise
            # Preserve mandatory pack fields when older schemas lack provenance columns.
            rate_rows = await _supabase_get("customer_rate_cards", {
                "customer_id": f"eq.{payload.customer_id}",
                "active": "eq.true",
                "confirmed_at": "not.is.null",
                "select": legacy_select,
            })
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Authoritative rate lookup unavailable") from exc

    metadata_rows = [
        row for row in rate_rows if isinstance(row, dict) and
        any(row.get(k) not in (None, "") for k in ("rate_card_id", "rate_card_version", "rate_card_hash"))
    ]
    metadata_payload = None
    if metadata_rows:
        binding = metadata_rows[0]
        try:
            payload_rows = await _supabase_get("customer_rate_card_metadata", {
                "customer_id": f"eq.{payload.customer_id}",
                "rate_card_id": f"eq.{binding.get('rate_card_id')}",
                "rate_card_version": f"eq.{binding.get('rate_card_version')}",
                "rate_card_hash": f"eq.{binding.get('rate_card_hash')}",
                "select": "rate_card_payload",
                "limit": "2",
            })
            if len(payload_rows) == 1 and isinstance(payload_rows[0].get("rate_card_payload"), dict):
                metadata_payload = payload_rows[0]["rate_card_payload"]
        except Exception:
            metadata_payload = None
    try:
        rate_card_provenance, _verified_rate_card = verify_rate_card_metadata(rate_rows, metadata_payload)
    except RateCardMetadataError as exc:
        raise HTTPException(status_code=409, detail=f"HOLD: {exc.code}") from None

    if len(profile_rows) != 1 or str(profile_rows[0].get("customer_id") or "") != payload.customer_id:
        raise HTTPException(status_code=409, detail="Confirmed contractor profile required for re-quote")
    profile = profile_rows[0]
    auth_vat_treatment = str(profile.get("vat_treatment") or profile.get("vat_mode") or "").strip()
    if not auth_vat_treatment:
        raise HTTPException(status_code=409, detail="Explicit VAT treatment required on confirmed profile")
    if profile.get("site_fee") in (None, ""):
        raise HTTPException(status_code=409, detail="Explicit site_fee required on confirmed profile")

    auth_rates = {
        "labour_rate_gbp": profile.get("hourly_rate"),
        "material_markup": profile.get("material_markup"),
        "vat_rate": profile.get("vat_rate"),
        "site_fee_gbp": profile.get("site_fee"),
        "vat_treatment": auth_vat_treatment,
    }
    rate_by_sku = {
        str(r.get("canonical_sku") or "").strip().upper(): r
        for r in rate_rows
        if str(r.get("customer_id") or "") == payload.customer_id
        and r.get("active") is True
        and r.get("confirmed_at")
    }
    import copy
    rebuilt_doors = copy.deepcopy(saved)
    for door in rebuilt_doors:
        if not isinstance(door, dict):
            continue
        door_mins = 0
        has_rate_mins = False
        for mat in (door.get("materials") or []):
            if not isinstance(mat, dict):
                continue
            sku = str(mat.get("part_code") or "").strip().upper()
            rrow = rate_by_sku.get(sku)
            if rrow is None:
                raise HTTPException(status_code=409, detail=f"Authoritative rate card missing for SKU {sku or 'UNKNOWN'}")
            mat["unit_cost_gbp"] = str(rrow.get("unit_material_rate_gbp"))
            mat["unit_labour_mins"] = rrow.get("labour_minutes")
            mat["description"] = rrow.get("description") or mat.get("part_needed") or sku
            mat["unit"] = rrow.get("unit") or mat.get("unit")
            # The database row is authoritative, including explicit False and NULL.
            # Overwrite saved extraction metadata so stale caller/snapshot values cannot
            # survive a re-quote; missing pack metadata remains missing and fails closed.
            mat["pack_rule"] = rrow.get("pack_rule")
            mat["pack_size"] = rrow.get("pack_size")
            mat["allow_zero_rate"] = rrow.get("allow_zero_rate")
            try:
                qty_val = int(mat.get("qty") or 0)
                mins_val = int(rrow.get("labour_minutes") or 0)
                door_mins += mins_val * qty_val
                has_rate_mins = True
            except (TypeError, ValueError):
                pass
        if has_rate_mins:
            door["labour_mins"] = door_mins

    canonical_auth = {
        **canonical,
        "rates": auth_rates,
        "vat_treatment": auth_vat_treatment,
        "doors": rebuilt_doors,
    }
    # Never trust caller-supplied commercial rate overrides in adjustments.
    safe_adjustments = {
        k: v for k, v in (payload.adjustments or {}).items()
        if k in {"exclude_door_ids"}
    }
    try:
        baseline = calculate_quote(canonical_auth, {})
        result = calculate_quote(canonical_auth, safe_adjustments)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid re-quote parameters") from exc
    money_fields = ("labour_gbp", "material_base_gbp", "material_total_gbp", "site_fee_gbp",
                    "subtotal_gbp", "vat_gbp", "gross_gbp")
    revision_diff = {}
    if baseline.get("status") == "REQUOTE_READY" and result.get("status") == "REQUOTE_READY":
        from decimal import Decimal
        for field in money_fields:
            before = Decimal(baseline[field])
            after = Decimal(result[field])
            revision_diff[field] = {"before": str(before), "after": str(after),
                                    "delta": str(after - before)}
    return scrub({"job_id": payload.job_id, "customer_id": payload.customer_id,
                  "credit_mutations": 0, "llm_calls": 0, "revision_diff": revision_diff,
                  **rate_card_provenance,
                  "previous_result": baseline, "result": result})


@router.post("/api/v1/sweep")
async def sweep(request: Request, _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    try:
        reclaimed = await _supabase_rpc("reclaim_stale_leases", {"p_limit": 50})
        output = []
        for lease in reclaimed:
            job_id = str(lease.get("job_id") or "")
            if not job_id:
                raise RuntimeError("Lease RPC returned a row without job_id")
            # Persistent delivery dedupe must precede chunk inspection.
            delivered = await _supabase_get("delivered_jobs", {
                "job_id": f"eq.{job_id}",
                "select": "job_id,gmail_message_id,customer_id,draft_id,output_pdf_sha256",
            })
            if delivered:
                output.append({"job_id": job_id, "action": "skip_already_delivered"})
                continue
            chunks = await _supabase_get("job_chunks", {
                "job_id": f"eq.{job_id}",
                "select": "chunk_index,status,page_start,page_end,extracted_json,sha256_hash,error_code",
                "order": "chunk_index.asc",
            })
            next_chunk = next((chunk for chunk in chunks if chunk.get("status") != "completed"), None)
            output.append({
                "job_id": job_id,
                "action": "resume_from_checkpoint" if next_chunk else "manual_review",
                "next_chunk_index": next_chunk.get("chunk_index") if next_chunk else None,
                "draft_creation": "not_attempted",
            })
        return scrub({"status": "ok", "reclaimed_count": len(reclaimed), "jobs": output})
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Stale lease sweep database read failed") from exc


@router.get("/api/v1/diag")
async def diagnostics(request: Request, _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    db = "unavailable"
    try:
        await _supabase_get("compliance_jobs", {"select": "job_id", "limit": "1"})
        db = "reachable"
    except Exception:
        db = "unavailable"
    deepseek_on = os.getenv("DEEPSEEK_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
    return scrub({"status": "ok", "deepseek_enabled": deepseek_on,
                  "telegram_write_actions_enabled": os.getenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "false").lower() in {"1", "true", "yes"},
                  "sentry_scrubber_active": bool(scrub), "database": db})


@router.get("/api/v1/diag/llm")
async def llm_diagnostics(request: Request, _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    return scrub({"production_ai_enabled": os.getenv("PRODUCTION_AI_ENABLED", "false").strip().lower() in {"true", "1", "yes"}, "deepseek_enabled": False,
                  "gemini_configured": bool(os.getenv("GEMINI_PAID_API_KEY") or os.getenv("GEMINI_BACKUP_API_KEYS")),
                  "llm_calls_during_diagnostic": 0})

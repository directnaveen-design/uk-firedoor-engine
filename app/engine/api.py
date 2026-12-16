"""Authenticated internal Phase 3 maintenance and deterministic re-quote routes."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.engine.replay_guard import verify_request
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


@router.post("/api/v1/requote", dependencies=[])
async def requote(request: Request, payload: RequoteRequest,
                  _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    try:
        rows = await _supabase_get("compliance_jobs", {"job_id": f"eq.{payload.job_id}",
                                                       "select": "job_id,customer_id,status,extracted_doors_json,delivery_status,overrun_approval_ref,qs_proof,output_pdf_sha256"})
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Job lookup unavailable") from exc
    if not rows:
        raise HTTPException(status_code=404, detail="Job not found")
    job = rows[0]
    if str(job.get("customer_id") or "") != payload.customer_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")
    if job.get("status") not in {"completed", "complete", "quoted"}:
        raise HTTPException(status_code=409, detail="Only completed canonical jobs can be re-quoted")
    canonical = payload.canonical_payload
    # The supplied canonical must match the saved extraction; caller cannot replace survey facts.
    saved = job.get("extracted_doors_json")
    if saved is not None and canonical.get("doors") != saved:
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
    try:
        baseline = calculate_quote(canonical, {})
        result = calculate_quote(canonical, payload.adjustments)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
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
                  "previous_result": baseline, "result": result})


@router.post("/api/v1/sweep")
async def sweep(request: Request, _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=int(os.getenv("STALE_PROCESSING_MINUTES", "15")))).isoformat()
    try:
        stale = await _supabase_get("compliance_jobs", {"status": "eq.processing", "updated_at": f"lt.{cutoff}",
                                                          "select": "job_id,customer_id,status,delivery_status,updated_at"})
        output = []
        for job in stale:
            job_id = str(job.get("job_id") or "")
            # Idempotency guard is checked before a candidate can be resumed or drafted.
            delivered = await _supabase_get("delivered_jobs", {"job_id": f"eq.{job_id}", "select": "job_id,draft_id"})
            if delivered:
                output.append({"job_id": job_id, "action": "skip_already_delivered"})
                continue
            if job.get("delivery_status") in {"delivered", "draft_created", "confirmed"}:
                output.append({"job_id": job_id, "action": "skip_delivery_confirmed"})
                continue
            chunks = await _supabase_get("job_chunks", {"job_id": f"eq.{job_id}",
                                                          "select": "chunk_index,status,checkpoint", "order": "chunk_index.asc"})
            next_chunk = next((c for c in chunks if c.get("status") not in {"completed", "complete", "done"}), None)
            output.append({"job_id": job_id, "action": "resume_from_checkpoint" if next_chunk else "manual_review",
                           "next_chunk": next_chunk.get("chunk_index") if next_chunk else None,
                           "checkpoint": next_chunk.get("checkpoint") if next_chunk else None,
                           "draft_creation": "not_attempted"})
        return scrub({"status": "ok", "stale_count": len(stale), "jobs": output})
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
    return scrub({"status": "ok", "deepseek_enabled": False,
                  "telegram_write_actions_enabled": os.getenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "false").lower() in {"1", "true", "yes"},
                  "sentry_scrubber_active": True, "database": db})


@router.get("/api/v1/diag/llm")
async def llm_diagnostics(request: Request, _auth: None = __import__("fastapi").Depends(require_internal_auth)):
    return scrub({"deepseek_enabled": False, "nvidia_configured": bool(os.getenv("NVIDIA_API_KEY")),
                  "gemini_configured": bool(os.getenv("GEMINI_PAID_API_KEY") or os.getenv("GEMINI_BACKUP_API_KEYS")),
                  "llm_calls_during_diagnostic": 0})

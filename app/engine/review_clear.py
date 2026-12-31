"""Audited one-step QA HOLD clear (``POST /admin/jobs/{job_id}/clear-review``).

Only non-commercial QA review codes may be cleared. Commercial, rate, VAT,
site-fee, census, duplicate-ID and security blockers are hard-denied, and the
promotion is written to an append-only audit table before an atomic,
fenced (compare-and-swap) release-state promotion.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable

import httpx

from app.engine.release_contract import RELEASE_READY, path_is_internal
from app.engine.webhook_secret import assess_webhook_secret

ALLOWED_REVIEW_CODES = frozenset({
    "MIXED_PAGE_LARGE_IMAGE_REVIEW",
    "XLSX_SCHEDULE_COMMENT_REVIEW",
    "DOCX_TRACKED_CHANGES_OR_COMMENTS",
    "HIDDEN_XLSX_COLUMN_DATA",
})

DENIED_BLOCKER_TOKENS = (
    "COMMERCIAL",
    "RATE",
    "VAT",
    "SITE_FEE",
    "SITE FEE",
    "CENSUS",
    "DUPLICATE",
    "SECURITY",
    "PRICING",
    "CREDIT",
    "UNMAPPED",
    "QUOTE_BLOCKED",
    "HOLD_NO_RATE",
    "PII",
    "INJECTION",
    "OVERDRAFT",
    "MALFORMED",
    "TRACKED_CHANGES_UNSAFE",
)

_JOB_COLUMNS = (
    "job_id,status,delivery_status,release_state,quote_blocked,needs_review,error_message,"
    "review_reasons,extracted_doors_json,total_surveyed,pdf_url,xlsx_url,"
    "output_pdf_sha256,output_xlsx_sha256,priced_pack_ready,xray_passed,pricing_rates_source,"
    "net_total_gbp,vat_total_gbp,gross_total_gbp,quote_totals"
)

_CODE_HEAD_RE = re.compile(r"^(?P<code>[A-Z][A-Z0-9_]{3,})")


class ReviewClearError(Exception):
    """Denial raised by the review-clear guard; mapped 1:1 to an HTTP status."""

    def __init__(self, status_code: int, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail or code

    def as_body(self) -> dict[str, Any]:
        return {"status": "denied", "code": self.code, "detail": self.detail}


def _config(base_url: str | None = None, api_key: str | None = None) -> tuple[str, str]:
    base = (base_url if base_url is not None else os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (api_key if api_key is not None else os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    return base, key


def _headers(key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def extract_blocker_codes(reasons: Iterable[Any] | None) -> list[str]:
    codes: list[str] = []
    for reason in reasons or []:
        text = str(reason or "").strip().upper()
        match = _CODE_HEAD_RE.match(text)
        if match:
            codes.append(match.group("code"))
    return list(dict.fromkeys(codes))


def denied_tokens_in(reasons: Iterable[Any] | None) -> list[str]:
    found: list[str] = []
    for reason in reasons or []:
        upper = str(reason or "").upper()
        for token in DENIED_BLOCKER_TOKENS:
            if token in upper and token not in found:
                found.append(token)
    return found


def _money(name: str, value: Any) -> Decimal:
    if value in (None, "") or isinstance(value, bool):
        raise ReviewClearError(409, "authoritative_pricing_required", f"{name} missing")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ReviewClearError(409, "authoritative_pricing_required", f"{name} not numeric") from exc
    if not amount.is_finite() or amount < 0:
        raise ReviewClearError(409, "authoritative_pricing_required", f"{name} invalid")
    return amount


def _doors(job: dict[str, Any]) -> list[dict[str, Any]]:
    raw = job.get("extracted_doors_json")
    if not isinstance(raw, list) or not raw:
        raise ReviewClearError(409, "census_parity_failed", "extracted doors unavailable")
    return [door for door in raw if isinstance(door, dict)]


def verify_census(job: dict[str, Any]) -> dict[str, Any]:
    """Re-verify door-ID census parity before any promotion."""
    doors = _doors(job)
    ids = [str(door.get("door_id") or "").strip().upper() for door in doors]
    if any(not door_id or door_id.startswith("UNKNOWN") for door_id in ids):
        raise ReviewClearError(409, "census_parity_failed", "missing or unknown door IDs")
    if len(set(ids)) != len(ids):
        raise ReviewClearError(409, "duplicate_door_id", "duplicate Door IDs in extraction")
    surveyed = job.get("total_surveyed")
    if surveyed is None:
        raise ReviewClearError(409, "census_parity_failed", "total_surveyed not recorded")
    try:
        surveyed_total = int(surveyed)
    except (TypeError, ValueError) as exc:
        raise ReviewClearError(409, "census_parity_failed", "total_surveyed not numeric") from exc
    if surveyed_total != len(ids):
        raise ReviewClearError(
            409, "census_parity_failed", f"census {surveyed_total} != extracted {len(ids)}"
        )
    return {"total_surveyed": surveyed_total, "unique_door_ids": len(set(ids))}


def verify_authoritative_pricing(job: dict[str, Any]) -> dict[str, str]:
    """Re-verify authoritative rate provenance and recomputed money parity."""
    if job.get("priced_pack_ready") is not True:
        raise ReviewClearError(409, "authoritative_pricing_required", "priced pack not ready")
    if str(job.get("pricing_rates_source") or "").strip().lower() != "profile_confirmed":
        raise ReviewClearError(409, "authoritative_pricing_required", "rate source not authoritative")
    net = _money("net_total_gbp", job.get("net_total_gbp"))
    vat = _money("vat_total_gbp", job.get("vat_total_gbp"))
    gross = _money("gross_total_gbp", job.get("gross_total_gbp"))
    if abs((net + vat) - gross) > Decimal("0.01"):
        raise ReviewClearError(409, "authoritative_pricing_required", "net + VAT != gross")
    return {"net_total_gbp": str(net), "vat_total_gbp": str(vat), "gross_total_gbp": str(gross)}


def verify_quote_schema(
    job: dict[str, Any],
    validator: Callable[[Any], list[str]] | None = None,
) -> None:
    """Re-verify the persisted READY quote schema used by the client workbook."""
    check = validator or _default_schema_validator()
    quote_totals = job.get("quote_totals")
    if not isinstance(quote_totals, dict) or not quote_totals:
        raise ReviewClearError(409, "quote_schema_incomplete", "persisted quote_totals missing")
    errors = check(quote_totals)
    if errors:
        raise ReviewClearError(409, "quote_schema_incomplete", "; ".join(errors[:3]))


def _default_schema_validator() -> Callable[[Any], list[str]]:
    try:
        from main import validate_ready_material_lines_schema  # local import avoids a cycle
    except Exception:  # noqa: BLE001 - fail closed when the schema guard is unavailable
        raise ReviewClearError(409, "quote_schema_incomplete", "schema validator unavailable") from None
    return validate_ready_material_lines_schema


def verify_xray(job: dict[str, Any]) -> None:
    if job.get("xray_passed") is not True:
        raise ReviewClearError(409, "xray_not_passed", "pre-draft X-Ray not recorded as passed")
    if not str(job.get("output_pdf_sha256") or "").strip() or not str(job.get("output_xlsx_sha256") or "").strip():
        raise ReviewClearError(409, "xray_not_passed", "audited artefact hashes missing")


def verify_client_pack(job: dict[str, Any]) -> None:
    for field in ("pdf_url", "xlsx_url"):
        path = str(job.get(field) or "").strip()
        if not path:
            raise ReviewClearError(409, "client_pack_not_ready", f"{field} missing")
        if path_is_internal(path) or "client_tender" not in path.casefold():
            raise ReviewClearError(409, "client_pack_not_ready", f"{field} is not a client pack artefact")


def classify_review_clear(job: dict[str, Any]) -> dict[str, Any]:
    """Apply the allowlist and the safety re-verification chain (no writes)."""
    if str(job.get("status") or "").strip().lower() != "completed":
        raise ReviewClearError(409, "job_not_on_review_hold", "job is not completed")
    if job.get("needs_review") is not True:
        raise ReviewClearError(409, "job_not_on_review_hold", "job has no review hold to clear")
    persisted = job.get("review_reasons")
    reasons = [str(r) for r in persisted if str(r or "").strip()] if isinstance(persisted, list) else []
    if not reasons:
        raise ReviewClearError(409, "review_reasons_missing", "no persisted review reasons")
    denied_tokens = denied_tokens_in(reasons)
    if denied_tokens:
        raise ReviewClearError(
            409, "commercial_or_safety_blocker", f"denied blocker(s): {', '.join(sorted(denied_tokens))}"
        )
    codes = extract_blocker_codes(reasons)
    if not codes:
        raise ReviewClearError(409, "review_reasons_missing", "no review code recorded")
    not_allowed = sorted(set(codes) - ALLOWED_REVIEW_CODES)
    if not_allowed:
        raise ReviewClearError(
            409, "blocker_not_clearable", f"not clearable: {', '.join(not_allowed)}"
        )
    census = verify_census(job)
    pricing = verify_authoritative_pricing(job)
    verify_quote_schema(job)
    verify_xray(job)
    verify_client_pack(job)
    return {
        "cleared_codes": codes,
        "review_reasons": reasons,
        "census": census,
        "pricing": pricing,
        "prior_release_state": str(job.get("release_state") or "").strip().upper(),
        "prior_delivery_status": str(job.get("delivery_status") or "").strip().lower(),
        "output_pdf_sha256": job.get("output_pdf_sha256"),
        "output_xlsx_sha256": job.get("output_xlsx_sha256"),
    }


async def _load_job(client: httpx.AsyncClient, base: str, key: str, job_id: str) -> dict[str, Any]:
    response = await client.get(
        f"{base}/rest/v1/compliance_jobs",
        params={"job_id": f"eq.{job_id}", "select": _JOB_COLUMNS, "limit": "1"},
        headers=_headers(key),
        timeout=15.0,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        raise ReviewClearError(404, "job_not_found", "job not found")
    return rows[0]


async def _write_audit(
    client: httpx.AsyncClient, base: str, key: str, job_id: str, actor: str, reason: str, verdict: dict[str, Any]
) -> str:
    body = {
        "job_id": job_id,
        "actor": actor,
        "reason": reason,
        "cleared_codes": verdict["cleared_codes"],
        "prior_release_state": verdict["prior_release_state"] or None,
        "requested_release_state": RELEASE_READY,
        "prior_delivery_status": verdict["prior_delivery_status"] or None,
        "output_pdf_sha256": verdict.get("output_pdf_sha256"),
        "output_xlsx_sha256": verdict.get("output_xlsx_sha256"),
    }
    try:
        response = await client.post(
            f"{base}/rest/v1/admin_review_clear_audit",
            headers=_headers(key, {"Prefer": "return=representation"}),
            json=body,
            timeout=15.0,
        )
        response.raise_for_status()
        rows = response.json()
    except Exception as exc:  # noqa: BLE001 - no audit row means no promotion
        raise ReviewClearError(503, "audit_write_failed", type(exc).__name__) from exc
    if not isinstance(rows, list) or not rows or not rows[0].get("id"):
        raise ReviewClearError(503, "audit_write_failed", "audit row not returned")
    return str(rows[0]["id"])


async def _fenced_promotion(
    client: httpx.AsyncClient, base: str, key: str, job_id: str, actor: str, prior: dict[str, Any]
) -> dict[str, Any]:
    params = {
        "job_id": f"eq.{job_id}",
        "status": "eq.completed",
        "needs_review": "eq.true",
    }
    if prior.get("prior_delivery_status"):
        params["delivery_status"] = f"eq.{prior['prior_delivery_status']}"
    if prior.get("prior_release_state"):
        params["release_state"] = f"eq.{prior['prior_release_state']}"
    body = {
        "needs_review": False,
        "quote_blocked": False,
        "release_state": RELEASE_READY,
        "delivery_status": "pending_callback",
        "review_cleared_at": datetime.now(timezone.utc).isoformat(),
        "review_cleared_by": actor[:120],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    response = await client.patch(
        f"{base}/rest/v1/compliance_jobs",
        params=params,
        headers=_headers(key, {"Prefer": "return=representation"}),
        json=body,
        timeout=20.0,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or len(rows) != 1:
        raise ReviewClearError(409, "concurrent_modification", "job state changed during clear")
    return rows[0]


async def clear_review(
    job_id: str,
    *,
    actor: str,
    reason: str,
    client: httpx.AsyncClient | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Clear one allowlisted QA hold with an append-only audit trail."""
    clean_job_id = str(job_id or "").strip()
    if not clean_job_id:
        raise ReviewClearError(400, "job_id_required", "job_id is required")
    actor_clean = str(actor or "").strip()
    reason_clean = str(reason or "").strip()
    if not actor_clean or not reason_clean:
        raise ReviewClearError(400, "actor_and_reason_required", "actor and reason are required")
    base, key = _config(base_url, api_key)
    if not base or not key:
        raise ReviewClearError(503, "database_unavailable", "database configuration unavailable")
    own_client = client is None
    http = client or httpx.AsyncClient(follow_redirects=False)
    try:
        job = await _load_job(http, base, key, clean_job_id)
        verdict = classify_review_clear(job)
        audit_id = await _write_audit(http, base, key, clean_job_id, actor_clean, reason_clean, verdict)
        promoted = await _fenced_promotion(http, base, key, clean_job_id, actor_clean, verdict)
        return {
            "status": "cleared",
            "job_id": clean_job_id,
            "audit_id": audit_id,
            "cleared_codes": verdict["cleared_codes"],
            "release_state": promoted.get("release_state", RELEASE_READY),
            "delivery_status": promoted.get("delivery_status", "pending_callback"),
        }
    finally:
        if own_client:
            await http.aclose()


def server_secret_ready(secret: str | None) -> bool:
    """Fail closed when the admin endpoint secret is missing/weak."""
    return assess_webhook_secret(secret)[0]

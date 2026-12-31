"""Stateless, PII-scrubbed proactive operations formatters."""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from app.security.pii_scrubber import scrub_text

TELEGRAM_MAX_CHARS = 4096
UNAVAILABLE = "Unavailable (not enough verified data)"

def _utc(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)

def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")

def _bounded(value: str, limit: int = TELEGRAM_MAX_CHARS) -> str:
    safe = scrub_text(str(value))
    if len(safe) <= limit:
        return safe
    suffix = "\n[TRUNCATED]"
    return scrub_text(safe[:limit-len(suffix)] + suffix)

def group_incidents(incidents: Iterable[dict[str, Any]], sample_limit: int = 3) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for event in incidents:
        if not isinstance(event, dict):
            continue
        root = str(event.get("root_cause") or "Unclassified incident").strip()
        layer = str(event.get("layer") or "UNKNOWN").strip().upper()
        groups.setdefault((root.casefold(), layer), []).append(event)
    result = []
    for (root_key, layer), events in sorted(groups.items()):
        root = min((str(e.get("root_cause") or "Unclassified incident").strip() for e in events), key=str.casefold)
        times = [_utc(e.get("seen_at") or e.get("timestamp")) for e in events]
        refs = sorted({scrub_text(str(e.get("reference") or e.get("job_ref") or "unknown")) for e in events})
        critical = any(str(e.get("severity") or "").upper() == "CRITICAL" or str(e.get("status") or "").lower() in {"failed","stuck","blocked"} for e in events)
        dedupe = hashlib.sha256(json.dumps([root_key, layer], separators=(",", ":")).encode()).hexdigest()[:24]
        result.append({"dedupe_key":dedupe,"root_cause":scrub_text(root),"layer":scrub_text(layer),
            "severity":"CRITICAL" if critical else "WARNING","affected_count":len(events),
            "sample_refs":refs[:max(0,sample_limit)],"first_seen_utc":_iso(min(times)),"last_seen_utc":_iso(max(times))})
    return result

def format_grouped_alerts(incidents: Iterable[dict[str, Any]], sample_limit: int = 3) -> str:
    alerts = group_incidents(incidents, sample_limit)
    if not alerts:
        return _bounded("No verified incidents.")
    chunks = [f"{a['severity']} — {a['root_cause']} [{a['layer']}]\nAffected: {a['affected_count']} | Dedupe: {a['dedupe_key']}\nRefs: {', '.join(a['sample_refs']) or 'none'}\nFirst seen: {a['first_seen_utc']} | Last seen: {a['last_seen_utc']}" for a in alerts]
    return _bounded("\n\n".join(chunks))

def format_gmail_triage(job: dict[str, Any], doors: Iterable[dict[str, Any]]) -> str:
    rows = [d for d in doors if isinstance(d, dict)]
    status_up = str(job.get("pricing_status") or "").strip().upper()
    pricing_ready = (
        not job.get("quote_blocked")
        and not any(tok in status_up for tok in ("QUOTE BLOCKED", "ON HOLD", "HOLD_NO_RATE", "HOLD_", "UNPRICED", "PENDING"))
        and not (status_up == "HOLD")
    )
    priced = []
    if pricing_ready:
        for door in rows:
            raw_amt = door.get("amount_gbp", door.get("total_parts_gbp"))
            if raw_amt in (None, "") or isinstance(raw_amt, bool):
                continue
            try:
                amount = Decimal(str(raw_amt))
            except (InvalidOperation, ValueError, TypeError):
                continue
            if amount.is_finite() and amount > 0:
                priced.append((amount, str(door.get("door_id") or "Unknown"), door))
    if pricing_ready and priced:
        amount, _id, door = sorted(priced, key=lambda x: (-x[0], x[1]))[0]
        spot = f"MANDATORY SPOT-CHECK — Door {door.get('door_id','Unknown')} | {door.get('rating','Unknown')} | £{amount.quantize(Decimal('0.01'))} | Source PDF page: {door.get('source_pdf_page_ref') or door.get('source_page') or 'Not recorded'}"
    else:
        spot = "MANDATORY SPOT-CHECK — No priced remedial line released; resolve scope/pricing before sending."
    bullets = [
        f"• Job: {scrub_text(str(job.get('job_ref') or 'Not recorded'))} — {scrub_text(str(job.get('site_ref') or 'site not recorded'))}",
        f"• Scope: {len(rows)} door record(s) supplied for owner review.",
        f"• Pricing: {scrub_text(str(job.get('pricing_status') or 'Not independently verified'))} — review all manual holds and exclusions.",
        f"• Delivery: {scrub_text(str(job.get('delivery_status') or 'Draft only; owner approval required'))} — do not auto-send.",
    ]
    return _bounded("OWNER REVIEW — 4-POINT TRIAGE\n" + "\n".join(bullets) + "\n\n" + spot)

def build_day7_deletion_certificate(job_ref: str, deleted_at_utc: datetime | str,
        deleted_artifacts: Iterable[str] = ("raw-surveys PDF","PII redaction vault")) -> str:
    if not str(job_ref or "").strip():
        raise ValueError("An exact job reference is required")
    timestamp = _iso(_utc(deleted_at_utc))
    artifacts = [scrub_text(str(x)) for x in deleted_artifacts]
    if not artifacts:
        raise ValueError("At least one deleted active artifact must be listed")
    backup = ("This certificate covers the listed active artifacts only. It does not certify "
        "deletion from logs, backups, replicas, or provider retention systems; those copies, "
        "if any, remain subject to their applicable retention and expiry controls.")
    return _bounded("DAY-7 ACTIVE-ARTIFACT DELETION CONFIRMATION\n"
        f"Job Ref: {scrub_text(str(job_ref))}\nDeletion timestamp (UTC): {timestamp}\n"
        "Deleted active artifacts: " + ", ".join(artifacts) + "\nBackup/log scope: " + backup)

def _safe_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        d = Decimal(str(val))
        return int(d) if d.is_finite() and d >= 0 and d == d.to_integral_value() else 0
    except (InvalidOperation, ValueError, TypeError):
        return 0

def _metric(label: str, metric: dict[str, Any]) -> str:
    sample = _safe_nonneg_int(metric.get("sample_size", 0))
    value = UNAVAILABLE
    if sample > 0:
        try:
            if "value" in metric and not isinstance(metric["value"], bool):
                d_val = Decimal(str(metric["value"]))
                if d_val.is_finite():
                    value = f"{d_val:.1f}%"
            elif "numerator" in metric and "denominator" in metric:
                num = Decimal(str(metric["numerator"]))
                den = Decimal(str(metric["denominator"]))
                if num.is_finite() and den.is_finite() and den > 0:
                    value = f"{num/den*100:.1f}%"
        except (InvalidOperation, ValueError, TypeError):
            value = UNAVAILABLE
    return f"{label}: {value} (n={sample})"

def format_weekly_scoreboard(metrics: dict[str, dict[str, Any]]) -> str:
    labels = (("operator_edit_rate","Operator Edit Rate"),("first_pass_qa_rate","First-Pass QA Rate"),
        ("unmapped_hold_rate","Unmapped Hold Rate"),("door_count_match_rate","Door-Count Match Rate"))
    lines = ["WEEKLY NORTH STAR SCOREBOARD"]
    for key,label in labels:
        lines.append(_metric(label, metrics.get(key) or {}))
    repeat = metrics.get("repeat_incident_count") or {}
    n = _safe_nonneg_int(repeat.get("sample_size", 0))
    value = str(_safe_nonneg_int(repeat.get("count", 0))) if n > 0 else UNAVAILABLE
    lines.append(f"Repeat Incident Count: {value} (n={n})")
    return _bounded("\n".join(lines))

def evaluate_door_pool_overrun(surveyed_doors: int, reserved_doors: int,
        overrun_approval_ref: str | None = None) -> dict[str, Any]:
    """Policy helper only; does not replace the authoritative credit/capture guard."""
    if isinstance(surveyed_doors, bool) or isinstance(reserved_doors, bool):
        raise ValueError("Door counts must be non-negative integers")
    if surveyed_doors < 0 or reserved_doors < 0:
        raise ValueError("Door counts cannot be negative")
    excess = max(0, surveyed_doors-reserved_doors)
    hold = excess > 0
    approval = str(overrun_approval_ref or "").strip()
    return {"status":"HOLD_TOPUP" if hold else "WITHIN_RESERVED_POOL","excess_doors":excess,
        "auto_capture_allowed":not hold or bool(approval),
        "overrun_approval_ref":scrub_text(approval) if approval else None}

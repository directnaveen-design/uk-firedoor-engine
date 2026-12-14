"""Grounded operations advisor: deterministic facts only; no unverified inference."""
from __future__ import annotations

def build_advisor_context(metrics: dict) -> dict:
    """Accept only pre-fetched, explicitly available metrics; mark absent facts unavailable."""
    allowed = {
        "active_contractors", "active_jobs", "pending_jobs", "processing_jobs",
        "held_jobs", "failed_24h", "credit_drift_count", "delivery_queue_count",
        "supabase_latency_ms", "render_latency_ms", "llm_quota_status",
    }
    facts = {}
    for key in allowed:
        value = metrics.get(key)
        facts[key] = value if key in metrics and value is not None else "UNAVAILABLE"
    return facts

def deterministic_answer(question: str, metrics: dict) -> str:
    facts = build_advisor_context(metrics)
    available = [f"{key}: {value}" for key, value in facts.items() if value != "UNAVAILABLE"]
    unavailable = [key for key, value in facts.items() if value == "UNAVAILABLE"]
    lines = ["Verified operations snapshot (no estimates):"]
    lines.extend(available or ["No verified metrics were supplied."])
    if unavailable:
        lines.append("Unavailable metrics: " + ", ".join(unavailable))
    lines.append("Safe next step: inspect the relevant tenant-scoped job/ledger records; no write action was performed.")
    return "\\n".join(lines)

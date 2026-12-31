"""Read-only owner operations intelligence for the v7 Telegram control centre.

All PostgREST projections and filters in this module are tied to the live schema
inspected for PR #8. Missing telemetry is reported as schema pending.
"""
from __future__ import annotations

import re
import html
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from app.security.pii_scrubber import scrub_text

PAGE_SIZE = 5
MAX_TELEGRAM_TEXT = 4096
QUERY_TIMEOUT = 8.0
UNAVAILABLE = "Unavailable (schema pending)"

PARENT_COMMANDS = {
    "/menu", "/start", "/dashboard", "/queue", "/job", "/customers",
    "/credits", "/health", "/report", "/ask",
}
SUBCOMMANDS = {
    "dashboard": {"today", "attention", "contractors", "workload", "revenue", "forecast"},
    "queue": {"active", "waiting", "processing", "stuck", "failed", "held", "overruns", "quota", "deadletter"},
    "job": {"trace", "diagnose", "chunks", "qa", "delivery", "credits", "history"},
    "customers": {"all", "active", "at_risk", "low_credits", "on_hold", "repeat_issues"},
    "credits": {"summary", "available", "reserved", "captured", "expiring", "drift", "overruns", "payments", "ledger"},
    "health": {"all", "services", "quota", "incidents", "webhooks", "storage", "workers", "controls"},
    "report": {"daily", "weekly", "contractors", "revenue", "credits", "sla", "failures", "ai_usage", "capacity"},
}
SCREEN_BUTTONS = [
    ("Needs Attention", "attention"), ("Dashboard", "dashboard"),
    ("Job Queue", "queue"), ("Find a Job", "find"),
    ("Contractors", "customers"), ("Credits & Payments", "credits"),
    ("System Health", "health"), ("Reports", "report"),
    ("Ask Ops AI", "ask"), ("Settings", "settings"),
]
JOB_SELECT = "job_id,external_job_key,customer_id,status,qa_flag,delivery_mode,credits_charged,attempt_count,sla_deadline_uk,processing_started_at,delivered_at,created_at,updated_at,door_count,pdf_page_count,goodwill_absorbed_credits"
LEGACY_JOB_SELECT = "job_id,customer_id,status,delivery_status,draft_status,draft_created_at,draft_error_code,created_at,updated_at"
CUSTOMER_SELECT = "customer_id,company_name,customer_code,status,account_status,credit_balance,cycle_start_date,cycle_end_date,created_at,updated_at"
CREDIT_LOT_SELECT = "id,customer_id,plan_code,granted_doors,reserved_doors,used_doors,revoked_doors,remaining_doors,effective_expiry_at,lot_status,single_use_lock"
LEDGER_SELECT = "ledger_id,customer_id,entry_type,ledger_state,credits_delta,balance_after,job_id,expiry_date,created_at"
PAYMENT_SELECT = "invoice_id,customer_id,invoice_number,amount_net_gbp,status,paid_at,due_at,created_at,doc_type,doors_purchased"
INCIDENT_SELECT = "id,occurred_at,severity,layer,affected_job_id,status,created_at"

def utc_stamp(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).strftime("%H:%M:%S UTC")

def parse_command(text: str) -> tuple[str, str]:
    raw = (text or "").strip()
    if not raw:
        return "", ""
    first, *rest = raw.split(maxsplit=1)
    command = first.split("@", 1)[0].lower()
    argument = rest[0].strip() if rest else ""
    if command in PARENT_COMMANDS:
        return command, argument
    return "", raw

_CALLBACK_CONTEXT: dict[str, dict[str, Any]] = {}

def callback_data(
    screen: str, page: int = 0, action: str = "screen", sub: str = "",
    *, argument: str = "", filter_value: str = "", origin: str = "",
    subject_ref: str = "",
) -> str:
    """Store exact message-specific navigation context behind an opaque token."""
    context = {"screen": str(screen)[:24], "page": max(0, int(page)), "action": str(action)[:12]}
    if sub:
        context["sub"] = str(sub)[:64]
    if argument:
        context["argument"] = str(argument)[:128]
    if filter_value:
        context["filter"] = str(filter_value)[:128]
    if origin:
        context["origin"] = str(origin)[:32]
    if subject_ref:
        context["subject_ref"] = str(subject_ref)[:64]
    token = secrets.token_hex(7)
    _CALLBACK_CONTEXT[token] = context
    while len(_CALLBACK_CONTEXT) > 512:
        _CALLBACK_CONTEXT.pop(next(iter(_CALLBACK_CONTEXT)))
    return "o:" + token

def callback_context(value: str) -> dict[str, Any]:
    raw = str(value or "")
    if raw.startswith("o:"):
        return dict(_CALLBACK_CONTEXT.get(raw[2:], {}))
    return {}

def callback_action(value: str) -> str:
    raw = str(value or "")
    if raw.startswith("o:"):
        return str(_CALLBACK_CONTEXT.get(raw[2:], {}).get("action", "unknown"))
    parts = raw.split(":")
    return parts[1] if len(parts) > 1 else "unknown"

def callback_token_expired(value: str) -> bool:
    raw = str(value or "")
    return raw.startswith("o:") and raw[2:] not in _CALLBACK_CONTEXT

def _button(label: str, data: str) -> dict:
    if len(data.encode("utf-8")) > 64:
        raise ValueError("callback_data exceeds Telegram's 64-byte limit")
    return {"text": label, "callback_data": data}

def menu_keyboard() -> dict:
    rows = []
    for i in range(0, len(SCREEN_BUTTONS), 2):
        rows.append([_button(label, callback_data(screen)) for label, screen in SCREEN_BUTTONS[i:i + 2]])
    rows.append([_button("⬅️ Back", callback_data("menu")), _button("🏠 Home", callback_data("menu")), _button("🔄 Refresh", callback_data("menu", 0, "refresh"))])
    return {"inline_keyboard": rows}

def navigation_keyboard(screen: str, page: int = 0, pages: int = 1, *, back: str = "menu", context: dict[str, Any] | None = None) -> dict:
    rows = []
    choices = {
        "dashboard": ["today", "attention", "contractors", "workload", "revenue", "forecast"],
        "job": ["trace", "diagnose", "chunks", "qa", "delivery", "credits", "history"],
        "queue": ["active", "waiting", "processing", "stuck", "failed", "held", "overruns", "quota", "deadletter"],
        "customers": ["all", "active", "at_risk", "low_credits", "on_hold", "repeat_issues"],
        "credits": ["summary", "available", "reserved", "captured", "expiring", "drift", "overruns", "payments", "ledger"],
        "health": ["all", "services", "quota", "incidents", "webhooks", "storage", "workers", "controls"],
        "report": ["daily", "weekly", "contractors", "revenue", "credits", "sla", "failures", "ai_usage", "capacity"],
    }
    options = choices.get(screen, [])
    context = dict(context or {})
    argument = str(context.get("argument") or "")
    filter_value = str(context.get("filter") or "")
    current_sub = str(context.get("sub") or "")
    for i in range(0, len(options), 3):
        rows.append([_button(item.replace("_", " ").title(), callback_data(
            screen, action="sub", sub=item, argument=argument, filter_value=filter_value
        )) for item in options[i:i + 3]])
    if pages > 1:
        pager = []
        if page > 0:
            pager.append(_button("◀️ Prev", callback_data(
                screen, page - 1, "page", current_sub, argument=argument, filter_value=filter_value
            )))
        if page + 1 < pages:
            pager.append(_button("Next ▶️", callback_data(
                screen, page + 1, "page", current_sub, argument=argument, filter_value=filter_value
            )))
        if pager:
            rows.append(pager)
    rows.append([
        _button("⬅️ Back", callback_data(back)),
        _button("🏠 Home", callback_data("menu")),
        _button("🔄 Refresh", callback_data(
            screen, page, "refresh", current_sub, argument=argument, filter_value=filter_value
        )),
    ])
    return {"inline_keyboard": rows}

def _fmt(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, (dict, list)):
        return "[structured data omitted]"
    return html.escape(scrub_text(str(value))[:160])

def _screen(title: str, lines: list[str], screen: str, page: int = 0, pages: int = 1, *, back: str = "menu", context: dict[str, Any] | None = None) -> tuple[str, dict]:
    body = [f"🏠 <b>{html.escape(scrub_text(title)[:100])}</b>", *lines, "", f"<i>Checked: {utc_stamp()}</i>"]
    text = "\n".join(body)
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[:MAX_TELEGRAM_TEXT - 24] + "\n[Output shortened]"
    return text, navigation_keyboard(screen, page, pages, back=back, context=context)

async def fetch_rows(client, table: str, select: str, params: dict | None = None) -> list[dict]:
    """Read-only, capped PostgREST query. Callers pass only inspected table/column names."""
    response = await client.get(
        f"{_supabase_url(client)}/rest/v1/{table}",
        headers=_supabase_headers(client),
        params={"select": select, "limit": "50", **(params or {})},
        timeout=QUERY_TIMEOUT,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise RuntimeError(f"Unexpected PostgREST response shape for {table}")
    return rows[:50]

# The repository functions below receive an already configured client with these
# attributes set by main.py. Tests inject a minimal fake client.
def _supabase_url(client) -> str:
    return str(getattr(client, "ops_supabase_url", "")).rstrip("/")

def _supabase_headers(client) -> dict:
    return dict(getattr(client, "ops_supabase_headers", {}))

def _pending(label: str, screen: str, page: int = 0, *, context: dict[str, Any] | None = None) -> tuple[str, dict]:
    return _screen(label, [UNAVAILABLE], screen, page, context=context)

def _job_line(row: dict) -> str:
    key = row.get("external_job_key") or row.get("job_id")
    return f"• <code>{_fmt(key)}</code> · {_fmt(row.get('status'))} · QA {_fmt(row.get('qa_flag'))} · updated {_fmt(row.get('updated_at'))}"

def _customer_line(row: dict) -> str:
    cid = str(row.get("customer_id") or "")
    masked = f"…{cid[-6:]}" if cid else "ID unavailable"
    return f"• {_fmt(row.get('company_name') or row.get('customer_code') or 'Contractor')} · <code>{masked}</code> · {_fmt(row.get('status') or row.get('account_status'))} · credits {_fmt(row.get('credit_balance'))}"

async def _query_jobs(client, sub: str, argument: str = "") -> list[dict]:
    now = datetime.now(timezone.utc)
    params: dict[str, str] = {"order": "updated_at.desc"}
    if sub == "processing":
        params["status"] = "eq.processing"
    elif sub == "waiting":
        params["status"] = "eq.pending"
    elif sub == "active":
        params["status"] = "in.(pending,processing)"
    elif sub == "failed":
        params["status"] = "eq.failed"
    elif sub == "held":
        params["status"] = "eq.held"
    elif sub == "stuck":
        params.update({"status": "eq.processing", "processing_started_at": f"lt.{(now - timedelta(minutes=15)).isoformat()}"})
    elif sub in {"today", "daily"}:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        params.update({"created_at": f"gte.{start.isoformat()}", "and": f"(created_at.lt.{(start + timedelta(days=1)).isoformat()})"})
    elif sub == "weekly":
        params["created_at"] = f"gte.{(now - timedelta(days=7)).isoformat()}"
    elif sub == "overruns":
        params["goodwill_absorbed_credits"] = "gt.0"
    elif sub == "job" and argument:
        if re.fullmatch(r"[0-9a-fA-F-]{36}", argument):
            params["job_id"] = f"eq.{argument}"
        else:
            params["external_job_key"] = f"eq.{argument}"

    survey_error = None
    try:
        survey_rows = await fetch_rows(client, "survey_jobs", JOB_SELECT, params)
    except Exception as exc:
        survey_error = exc
        survey_rows = []

    legacy_params: dict[str, str] = {"order": "updated_at.desc"}
    for key in ("status", "created_at"):
        if key in params:
            legacy_params[key] = params[key]
    if "and" in params:
        legacy_params["and"] = params["and"]
    if sub == "stuck":
        stale_before = (now - timedelta(minutes=15)).isoformat()
        draft_before = (now - timedelta(minutes=4)).isoformat()
        legacy_params.pop("status", None)
        legacy_params["or"] = (
            f"(and(status.eq.processing,updated_at.lt.{stale_before}),"
            f"and(status.eq.completed,draft_created_at.is.null,updated_at.lt.{draft_before},"
            f"or(delivery_status.is.null,delivery_status.neq.held)))"
        )
    if sub == "job" and argument:
        legacy_params["job_id"] = f"eq.{argument}"
    try:
        legacy_rows = await fetch_rows(client, "compliance_jobs", LEGACY_JOB_SELECT, legacy_params)
    except Exception as legacy_error:
        if survey_error is not None:
            raise RuntimeError("Both survey_jobs and compliance_jobs reads failed") from legacy_error
        if sub == "stuck" and survey_rows:
            raise RuntimeError("Completed-job overdue-draft check could not be verified") from legacy_error
        if survey_rows:
            return survey_rows
        raise RuntimeError("compliance_jobs read failed") from legacy_error

    if sub == "overruns":
        if survey_error is not None:
            raise RuntimeError("Overrun jobs could not be read") from survey_error
        return survey_rows
    if sub == "stuck":
        terminal_hold_states = {
            "HOLD_TIER_B_MANUAL",
            "HOLD_MISSING_ATTACHMENT",
            "HOLD_MALFORMED_ATTACHMENT_META",
            "HOLD_OCR_REVIEW",
        }

        def _is_terminal_hold(row: dict) -> bool:
            status_val = str(row.get("status") or "").strip().lower()
            deliv_val = str(row.get("delivery_status") or "").strip().lower()
            rel_val = str(row.get("release_state") or "").strip().upper()
            if status_val == "completed" and (deliv_val == "held" or rel_val in terminal_hold_states):
                return True
            return False

        combined = {
            str(row.get("job_id")): row
            for row in survey_rows
            if row.get("job_id") and not _is_terminal_hold(row)
        }
        combined.update({
            str(row.get("job_id")): row
            for row in legacy_rows
            if row.get("job_id") and not _is_terminal_hold(row)
        })
        return list(combined.values())
    if survey_error is not None and not legacy_rows:
        raise RuntimeError("survey_jobs read failed") from survey_error
    return survey_rows if survey_rows else legacy_rows

async def _query_customers(client, sub: str, customer_id: str = "") -> list[dict]:
    params: dict[str, str] = {"order": "updated_at.desc"}
    if customer_id:
        # Mandatory tenant isolation: exact customer_id equality on every detail read.
        params["customer_id"] = f"eq.{customer_id}"
    elif sub == "active":
        params["status"] = "eq.active"
    elif sub == "on_hold":
        params["account_status"] = "eq.on_hold"
    elif sub == "low_credits":
        params["credit_balance"] = "lte.0"
    return await fetch_rows(client, "customers", CUSTOMER_SELECT, params)

async def _query_credits(client, sub: str, customer_id: str = "") -> list[dict]:
    if sub == "payments":
        params = {"order": "created_at.desc"}
        if customer_id:
            params["customer_id"] = f"eq.{customer_id}"
        return await fetch_rows(client, "invoices_payments", PAYMENT_SELECT, params)
    if sub == "ledger":
        params = {"order": "created_at.desc"}
        if customer_id:
            params["customer_id"] = f"eq.{customer_id}"
        return await fetch_rows(client, "credit_ledger", LEDGER_SELECT, params)
    params = {"order": "effective_expiry_at.asc"}
    if sub == "expiring":
        now = datetime.now(timezone.utc)
        params["effective_expiry_at"] = f"gte.{now.isoformat()}"
        params["and"] = f"(effective_expiry_at.lte.{(now + timedelta(days=30)).isoformat()})"
    if customer_id:
        params["customer_id"] = f"eq.{customer_id}"
    return await fetch_rows(client, "credit_lots", CREDIT_LOT_SELECT, params)

async def next_best_actions(client) -> list[str]:
    """Rank a small, deterministic set of owner actions from verified operational rows."""
    actions: list[tuple[int, str, str]] = []
    jobs = await _query_jobs(client, "stuck")
    for row in jobs[:5]:
        label = scrub_text(str(row.get("external_job_key") or row.get("job_id") or "job"))
        actions.append((1, str(row.get("updated_at") or ""), f"Investigate stalled job {html.escape(label[:48])}"))
    incidents = await fetch_rows(client, "incidents", INCIDENT_SELECT, {"status": "eq.open", "order": "occurred_at.desc", "limit": "10"})
    severity_rank = {"CRITICAL": 0, "HIGH": 1, "WARN": 2, "WARNING": 2, "MEDIUM": 3, "LOW": 4}
    for row in incidents:
        severity = html.escape(scrub_text(str(row.get("severity") or "UNKNOWN").upper())[:20])
        layer = scrub_text(str(row.get("layer") or "operations"))
        actions.append((severity_rank.get(str(row.get("severity") or "").upper(), 5), str(row.get("occurred_at") or ""), f"Review {severity} incident in {html.escape(layer[:36])}"))
    alerts = await fetch_rows(client, "exceptions_and_alerts", "alert_id,severity,source_type,resolution_status,created_at", {"resolution_status": "eq.open", "order": "created_at.desc", "limit": "10"})
    for row in alerts:
        severity = html.escape(scrub_text(str(row.get("severity") or "UNKNOWN").upper())[:20])
        source = scrub_text(str(row.get("source_type") or "exception"))
        actions.append((severity_rank.get(str(row.get("severity") or "").upper(), 5) + 1, str(row.get("created_at") or ""), f"Review open {severity} {html.escape(source[:32])} item"))
    actions.sort(key=lambda item: (item[0], item[1]))
    return [f"{i}. {line}" for i, (_rank, _stamp, line) in enumerate(actions[:5], 1)] or ["No priority items found in the inspected records."]

async def resolve_screen(client, screen: str, sub: str = "", argument: str = "", page: int = 0, filter_value: str = "") -> tuple[str, dict]:
    """Resolve an owner screen using only fixed, schema-backed projections."""
    screen = (screen or "menu").lower()
    sub = (sub or "").lower()
    page = max(0, int(page))
    context = {"sub": sub, "argument": argument, "filter": filter_value}
    def render(*args, **kwargs):
        kwargs.setdefault("context", context)
        return _screen(*args, **kwargs)
    if screen == "menu":
        text, _ = render("Owner Control Centre", ["Choose an area. All controls are read-only in Phase 1–2."], "menu")
        return text, menu_keyboard()
    if screen == "find":
        return render("Find a Job", ["Send a job ID, incident ID, masked customer ID, or a keyword such as <code>stuck jobs</code> as a normal message."], "find")
    if screen == "settings":
        return render("Settings", ["Safety level: L0 Read + L1 Refresh/Acknowledge only", "L2/L3 writes: disabled and deferred to PR #9", "Credit ledger edits / quote sending: prohibited"], "settings")
    if screen == "ask":
        return render("Ask Ops AI", ["Ask a question using <code>/ask your question</code>. Answers use approved read-only records only."], "ask")
    if screen in {"queue", "attention", "dashboard", "job"}:
        if screen == "job":
            if sub == "chunks":
                return _pending("Job · Chunks", "job", context=context)
            rows = await _query_jobs(client, "job", argument)
            if not rows:
                return render("Job", ["No matching job was found in the inspected job keys."], "job")
            row = rows[0]
            actual_id = str(row.get("job_id") or "")
            if sub in {"chunks", "trace"}:
                history = await fetch_rows(client, "job_events", "from_status,to_status,from_delivery_status,to_delivery_status,attempt_count,created_at", {"job_id": f"eq.{actual_id}", "order": "created_at.desc"})
                lines = [f"• {_fmt(e.get('from_status'))} → {_fmt(e.get('to_status'))} · {_fmt(e.get('created_at'))}" for e in history[:PAGE_SIZE]]
                return render("Job · Trace", lines or ["No job event history recorded."], "job")
            if sub == "history":
                history = await fetch_rows(client, "job_events", "from_status,to_status,from_delivery_status,to_delivery_status,attempt_count,created_at", {"job_id": f"eq.{actual_id}", "order": "created_at.desc"})
                lines = [f"• {_fmt(e.get('from_status'))} → {_fmt(e.get('to_status'))} · attempts {_fmt(e.get('attempt_count'))} · {_fmt(e.get('created_at'))}" for e in history[:PAGE_SIZE]]
                return render("Job · History", lines or ["No job event history recorded."], "job")
            if sub == "qa":
                qa = await fetch_rows(client, "qa_exceptions", "external_exception_id,door_id,exception_type,resolution_status", {"job_id": f"eq.{actual_id}", "limit": "20"})
                lines = [f"• {_fmt(e.get('exception_type'))} · {_fmt(e.get('resolution_status'))}" for e in qa[:PAGE_SIZE]]
                return render("Job · QA", lines or ["No QA exception rows found."], "job")
            if sub == "credits":
                ledger = await fetch_rows(client, "credit_ledger", "entry_type,ledger_state,credits_delta,balance_after,created_at", {"job_id": f"eq.{actual_id}", "order": "created_at.desc"})
                lines = [f"• {_fmt(e.get('entry_type'))}/{_fmt(e.get('ledger_state'))} · delta {_fmt(e.get('credits_delta'))} · {_fmt(e.get('created_at'))}" for e in ledger[:PAGE_SIZE]]
                return render("Job · Credits", lines or ["No job-linked credit ledger entries."], "job")
            if sub == "delivery":
                return render("Job · Delivery", [f"Mode: {_fmt(row.get('delivery_mode'))}", f"Delivered at: {_fmt(row.get('delivered_at'))}", "Storage object paths are intentionally withheld."], "job")
            if sub == "diagnose":
                return render("Job · Diagnose", [f"State: {_fmt(row.get('status'))}", f"Attempts: {_fmt(row.get('attempt_count'))}", "Detailed error text is withheld to prevent accidental PII disclosure.", "Recommended: inspect secured server logs and the QA evidence pack."], "job")
            lines = [
                f"Job: <code>{_fmt(row.get('external_job_key') or row.get('job_id'))}</code>",
                f"State: {_fmt(row.get('status'))} · Attempts: {_fmt(row.get('attempt_count'))}",
                f"Doors/pages: {_fmt(row.get('door_count'))}/{_fmt(row.get('pdf_page_count'))}",
                f"QA flag: {_fmt(row.get('qa_flag'))} · Delivery mode: {_fmt(row.get('delivery_mode'))}",
                f"Credits charged: {_fmt(row.get('credits_charged'))}",
                f"Created/updated: {_fmt(row.get('created_at'))} / {_fmt(row.get('updated_at'))}",
                f"SLA deadline: {_fmt(row.get('sla_deadline_uk'))}",
                "Raw errors, email addresses, postcode and PDF content are not displayed.",
            ]
            return render("Job Detail", lines, "job")
        if screen == "queue":
            if sub == "deadletter":
                rows = await fetch_rows(
                    client,
                    "compliance_jobs",
                    LEGACY_JOB_SELECT,
                    {"status": "eq.quarantined", "order": "updated_at.desc"},
                )
                lines = [_job_line(row) for row in rows]
                if not rows:
                    lines = ["No quarantined jobs in the current capped query."]
                pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
                selected = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
                return render(
                    "Job Queue · deadletter",
                    [_job_line(row) for row in selected] or lines,
                    "queue",
                    page,
                    pages,
                )
            if sub == "overruns":
                rows = await _query_jobs(client, "overruns")
                lines = [_job_line(r) + f" · absorbed credits {_fmt(r.get('goodwill_absorbed_credits'))}" for r in rows]
            elif sub == "quota":
                rows = await fetch_rows(client, "quota_events", "job_id,quota_date,status,created_at", {"order": "created_at.desc"})
                lines = [f"• {_fmt(r.get('quota_date'))} · {_fmt(r.get('status'))} · job {_fmt(r.get('job_id'))}" for r in rows]
            else:
                rows = await _query_jobs(client, sub or "active")
                if sub == "active":
                    rows = [r for r in rows if str(r.get("status", "")).lower() not in {"completed", "delivered", "failed"}]
                if sub == "stuck":
                    lines = [
                        _job_line(r) + (
                            " · completed; overdue Gmail draft (draft_created_at missing)"
                            if str(r.get("status", "")).lower() == "completed" and not r.get("draft_created_at")
                            else " · stale processing"
                        )
                        for r in rows
                    ]
                else:
                    lines = [_job_line(r) for r in rows]
            if not rows:
                lines = ["No matching records in the current capped query."]
            pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
            selected = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
            page_lines = lines[page*PAGE_SIZE:(page+1)*PAGE_SIZE] if sub in {"quota", "overruns", "stuck"} else [_job_line(r) for r in selected]
            return render(f"Job Queue · {sub or 'active'}", page_lines, "queue", page, pages)
        if screen == "attention":
            lines = await next_best_actions(client)
            return render("Needs Attention · Next Best Actions", lines[:5], "attention")
        if screen == "dashboard":
            priorities = await next_best_actions(client)
            if sub == "contractors":
                rows = await _query_customers(client, "all")
                return render("Dashboard · Contractors", [f"Contractor records returned: {len(rows)} (capped sample).", "Next Best Action:", *priorities], "dashboard")
            if sub == "revenue":
                rows = await _query_credits(client, "payments")
                lines = [f"• {_fmt(r.get('invoice_number') or r.get('invoice_id'))} · {_fmt(r.get('status'))} · amount £{_fmt(r.get('amount_net_gbp'))}" for r in rows[:PAGE_SIZE]]
                return render("Dashboard · Revenue (recent invoice sample)", [*lines, "Next Best Action:", *priorities], "dashboard")
            if sub == "forecast":
                return render("Dashboard · Forecast", [UNAVAILABLE, "Next Best Action:", *priorities], "dashboard")
            if sub == "workload":
                rows = await _query_jobs(client, "active")
                counts: dict[str, int] = {}
                for r in rows:
                    status = str(r.get("status") or "unknown")
                    counts[status] = counts.get(status, 0) + 1
                workload_lines = [f"• {_fmt(k)}: {v}" for k, v in sorted(counts.items())]
                if not workload_lines:
                    workload_lines = ["No job rows returned."]
                return render("Dashboard · Workload", [*workload_lines, "Next Best Action:", *priorities], "dashboard")
            if sub == "attention":
                return render("Dashboard · Attention", ["Next Best Action:", *priorities], "dashboard")
            rows = await _query_jobs(client, "today")
            return render("Dashboard · Today", [f"Jobs created today (UTC, capped sample): {len(rows)}", "Query is filtered by the live created_at column.", "Next Best Action:", *priorities], "dashboard")
    if screen == "customers":
        if sub in {"at_risk", "repeat_issues"}:
            alerts = await fetch_rows(client, "exceptions_and_alerts", "alert_id,customer_id,severity,source_type,resolution_status,created_at", {"resolution_status": "eq.open", "order": "created_at.desc"})
            counts: dict[str, int] = {}
            for alert in alerts:
                cid = str(alert.get("customer_id") or "")
                if cid:
                    counts[cid] = counts.get(cid, 0) + 1
            ids = [cid for cid, count in counts.items() if sub == "at_risk" or count > 1][:PAGE_SIZE]
            rows = []
            for cid in ids:
                rows.extend(await _query_customers(client, "all", cid))
            lines = [f"{_customer_line(row)} · open issues {counts.get(str(row.get('customer_id')), 0)}" for row in rows]
            return render(f"Contractors · {sub}", lines or ["No verified open-exception records in the capped query."], "customers")
        rows = await _query_customers(client, sub or "all", argument if argument else "")
        if argument:
            rows = [r for r in rows if str(r.get("customer_id", "")) == argument]
            if not rows:
                return render("Contractor Detail", ["No contractor matched that exact customer_id."], "customers")
            cid = str(rows[0].get("customer_id") or "")
            jobs = await fetch_rows(client, "survey_jobs", JOB_SELECT, {"customer_id": f"eq.{cid}", "order": "updated_at.desc"})
            lots = await fetch_rows(client, "credit_lots", CREDIT_LOT_SELECT, {"customer_id": f"eq.{cid}", "order": "effective_expiry_at.asc"})
            lines = [_customer_line(rows[0]), f"Recent jobs for this contractor: {len(jobs)} (capped sample)", f"Credit lots for this contractor: {len(lots)} (capped sample)"]
            lines.extend(_job_line(job) for job in jobs[:2])
            return render("Contractor Detail", lines, "customers")
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        lines = [_customer_line(r) for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
        return render(f"Contractors · {sub or 'all'}", lines or ["No matching contractor records."], "customers", page, pages)
    if screen == "credits":
        if sub == "drift":
            rows = await fetch_rows(client, "v_wallet_reconciliation", "wallet_conservation_drift", {"limit": "1"})
            return render("Credits · Drift", [f"Wallet conservation drift: {_fmt(rows[0].get('wallet_conservation_drift'))}" if rows else "No reconciliation row returned."], "credits")
        if sub == "overruns":
            rows = await _query_jobs(client, "overruns")
            lines = [_job_line(r) + f" · absorbed credits {_fmt(r.get('goodwill_absorbed_credits'))}" for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
        elif sub == "payments":
            rows = await _query_credits(client, "payments")
            lines = [f"• {_fmt(r.get('invoice_number') or r.get('invoice_id'))} · {_fmt(r.get('status'))} · £{_fmt(r.get('amount_net_gbp'))}" for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
        elif sub == "ledger":
            rows = await _query_credits(client, "ledger")
            lines = [f"• {_fmt(r.get('entry_type'))}/{_fmt(r.get('ledger_state'))} · Δ {_fmt(r.get('credits_delta'))} · {_fmt(r.get('created_at'))}" for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
        else:
            def _safe_int_val(raw_v: Any) -> int:
                try:
                    return int(raw_v or 0) if not isinstance(raw_v, bool) else 0
                except (TypeError, ValueError):
                    return 0
            rows = await _query_credits(client, sub or "summary")
            if sub == "available":
                rows = [r for r in rows if _safe_int_val(r.get("remaining_doors")) > 0]
            elif sub == "reserved":
                rows = [r for r in rows if _safe_int_val(r.get("reserved_doors")) > 0]
            elif sub == "captured":
                rows = [r for r in rows if _safe_int_val(r.get("used_doors")) > 0]
            elif sub == "expiring":
                rows = [r for r in rows if r.get("effective_expiry_at")]
            lines = [f"• lot {_fmt(r.get('plan_code'))} · remaining {_fmt(r.get('remaining_doors'))} · reserved {_fmt(r.get('reserved_doors'))} · used {_fmt(r.get('used_doors'))} · expiry {_fmt(r.get('effective_expiry_at'))}" for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        return render(f"Credits · {sub or 'summary'}", lines or ["No matching credit records."], "credits", page, pages)
    if screen == "health":
        if sub in {"workers", "webhooks"}:
            return _pending(f"System Health · {sub}", "health")
        if sub == "incidents" or sub in {"", "all"}:
            probe = await fetch_rows(client, "compliance_jobs", "job_id", {"limit": "1"})
            rows = await fetch_rows(client, "incidents", INCIDENT_SELECT, {"order": "occurred_at.desc"})
            lines = [
                "FastAPI process: responding (this webhook)",
                "Supabase query: reachable (read-only probe)" if isinstance(probe, list) else UNAVAILABLE,
                "Render worker telemetry: " + UNAVAILABLE,
            ]
            lines.extend(f"• {_fmt(r.get('severity'))} · {_fmt(r.get('layer'))} · {_fmt(r.get('status'))} · {_fmt(r.get('occurred_at'))}" for r in rows[:PAGE_SIZE])
        elif sub == "storage":
            rows = await fetch_rows(client, "storage_deletion_events", "job_id,bucket_id,deleted_at", {"order": "deleted_at.desc"})
            lines = [f"• deletion event · {_fmt(r.get('bucket_id'))} · {_fmt(r.get('deleted_at'))}" for r in rows[:PAGE_SIZE]]
        elif sub == "quota":
            rows = await fetch_rows(client, "quota_events", "job_id,quota_date,status,created_at", {"order": "created_at.desc"})
            lines = [f"• quota event · {_fmt(r.get('quota_date'))} · {_fmt(r.get('status'))}" for r in rows[:PAGE_SIZE]]
        elif sub == "controls":
            lines = ["Telegram writes: disabled by default", "DeepSeek: startup-locked off", "Owner allowlist + webhook secret: enforced", "No quote-send or ledger-edit controls exposed."]
        else:
            probe = await fetch_rows(client, "compliance_jobs", "job_id", {"limit": "1"})
            lines = ["FastAPI process: responding (this webhook)", "Supabase query: reachable (read-only probe)" if isinstance(probe, list) else UNAVAILABLE, "Render worker health: " + UNAVAILABLE]
        return render(f"System Health · {sub or 'all'}", lines or ["No records returned."], "health")
    if screen == "report":
        if sub in {"ai_usage", "capacity"}:
            return _pending(f"Reports · {sub}", "report")
        if sub in {"daily", "weekly", "sla", "failures"}:
            rows = await _query_jobs(client, "failed" if sub == "failures" else ("today" if sub == "daily" else ("weekly" if sub == "weekly" else "active")))
            if sub == "sla":
                rows = [r for r in rows if r.get("sla_deadline_uk")]
            lines = [_job_line(r) for r in rows[:PAGE_SIZE]]
        elif sub == "contractors":
            rows = await _query_customers(client, "all")
            lines = [_customer_line(r) for r in rows[:PAGE_SIZE]]
        elif sub == "revenue":
            rows = await _query_credits(client, "payments")
            lines = [f"• {_fmt(r.get('invoice_number') or r.get('invoice_id'))} · {_fmt(r.get('status'))} · £{_fmt(r.get('amount_net_gbp'))}" for r in rows[:PAGE_SIZE]]
        else:
            rows = await _query_credits(client, "summary")
            lines = [f"• {_fmt(r.get('plan_code'))} · remaining {_fmt(r.get('remaining_doors'))}" for r in rows[:PAGE_SIZE]]
        return render(f"Report · {sub}", lines or ["No records returned."], "report")
    text, _ = render("Owner Control Centre", ["Unknown screen. Return Home."], "menu")
    return text, menu_keyboard()

async def resolve_search(client, query: str) -> tuple[str, dict]:
    q = (query or "").strip()
    low = q.lower()
    if not q:
        return await resolve_screen(client, "find")
    if re.fullmatch(r"fd_[A-Za-z0-9_-]{6,64}", q):
        return await resolve_screen(client, "job", argument=q)
    uuid_pattern = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}"
    if re.fullmatch(uuid_pattern, q):
        job_rows = await _query_jobs(client, "job", q)
        if job_rows:
            return await resolve_screen(client, "job", argument=q)
        incidents = await fetch_rows(client, "incidents", INCIDENT_SELECT, {"id": f"eq.{q}", "limit": "1"})
        if incidents:
            row = incidents[0]
            return _screen("Incident", [
                f"Severity: {_fmt(row.get('severity'))}", f"Layer: {_fmt(row.get('layer'))}",
                f"Status: {_fmt(row.get('status'))}", f"Occurred: {_fmt(row.get('occurred_at'))}"
            ], "health")
        customers = await _query_customers(client, "all", q)
        if customers:
            return await resolve_screen(client, "customers", sub="all", argument=q)
        return _screen("Search", ["No record matched that exact UUID. No suffix or capped-sample inference was used."], "find")
    if "stuck" in low:
        return await resolve_screen(client, "queue", "stuck")
    if low in {"failed jobs", "failed"}:
        return await resolve_screen(client, "queue", "failed")
    if low in {"waiting jobs", "pending jobs"}:
        return await resolve_screen(client, "queue", "waiting")
    suffix = q.lstrip("…").lstrip(".")
    if re.fullmatch(r"[0-9a-fA-F]{6,12}", suffix):
        return _screen("Search", [
            "A masked customer-ID suffix is not an exact identity. Send the full customer UUID; no contractor has been opened."
        ], "find")
    return _screen("Search", [
        "No verified match. Search supports exact job keys, full customer UUIDs, incident UUIDs and known operational keywords; no broad PII search is performed."
    ], "find")

def advisor_answer(question: str, facts: dict) -> str:
    """Deterministic verified-data response; no LLM and no generated SQL."""
    available = {k: v for k, v in facts.items() if v is not None}
    missing = [k for k, v in facts.items() if v is None]
    finding = "; ".join(f"{k}={_fmt(v)}" for k, v in available.items()) or "No verified matching records."
    evidence = ", ".join(available.keys()) or "No schema-backed evidence available."
    impact = "Operational impact cannot be quantified from the available records." if missing else "Impact is limited to the verified records shown."
    fix = "Review the identified tenant-scoped records; do not retry or alter credits from Telegram."
    action = "Read-only. No write action performed."
    freshness = f"Checked: {utc_stamp()}"
    return "\n".join([f"Finding: {finding}", f"Evidence: {evidence}", f"Impact: {impact}", f"Recommended Fix: {fix}", f"Action: {action}", f"Freshness: {freshness}", f"Unavailable: {', '.join(missing) if missing else 'none'}"])

async def answer_ops_question(client, question: str) -> tuple[str, dict]:
    if not str(question or "").strip():
        return _screen("Ask Ops AI", ["Usage: send <code>/ask your question</code>. Example: <code>/ask are there any stuck jobs?</code>"], "ask")
    q = (question or "").lower()
    facts: dict[str, Any] = {}
    if "incident" in q:
        rows = await fetch_rows(client, "incidents", "id,severity,layer,status,occurred_at", {"order": "occurred_at.desc"})
        facts["recent_incident_count_sample"] = len(rows)
    elif "credit" in q or "drift" in q:
        rows = await fetch_rows(client, "v_wallet_reconciliation", "wallet_conservation_drift", {"limit": "1"})
        facts["wallet_conservation_drift"] = rows[0].get("wallet_conservation_drift") if rows else None
    elif "job" in q or "stuck" in q or "queue" in q:
        rows = await _query_jobs(client, "active")
        facts["active_job_sample_count"] = len(rows)
    else:
        facts["verified_metric"] = None
    facts.setdefault("schema_pending_metric", None)
    return _screen("Ask Ops AI · Verified Data", advisor_answer(question, facts).splitlines(), "ask")

async def callback_screen(client, callback: str) -> tuple[str, dict]:
    """Resolve navigation from the exact opaque token context, never global last-view state."""
    raw = str(callback or "")
    if raw.startswith("o:"):
        context = callback_context(raw)
        if not context:
            return (
                "⌛ This button expired after a server restart — tap Home or Refresh.",
                menu_keyboard(),
            )
        screen = str(context.get("screen", "menu"))
        sub = str(context.get("sub", ""))
        argument = str(context.get("argument", ""))
        filter_value = str(context.get("filter", ""))
        page = max(0, int(context.get("page", 0)))
        return await resolve_screen(
            client, screen, sub=sub, argument=argument, page=page, filter_value=filter_value
        )
    return (
        "⌛ This button is from an older menu — tap Home or Refresh.",
        menu_keyboard(),
    )

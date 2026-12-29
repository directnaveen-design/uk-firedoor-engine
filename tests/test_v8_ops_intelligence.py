import asyncio
import re
from datetime import datetime, timezone

import pytest

import main
from app.ops import intelligence as ops
from app.security.pii_scrubber import scrub_text


class FakeResponse:
    def __init__(self, data=None, status_code=200, text=""):
        self._data = data if data is not None else []
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            request = httpx.Request("POST", "https://fake.test")
            response = httpx.Response(self.status_code, request=request, text=self.text)
            raise httpx.HTTPStatusError("HTTP error", request=request, response=response)

    def json(self):
        return self._data


class FakeReadClient:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = []
        self.ops_supabase_url = "https://project.supabase.co"
        self.ops_supabase_headers = {"apikey": "test", "Authorization": "Bearer test"}

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, params, timeout))
        return FakeResponse(self.rows)

    async def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url, json, timeout))
        return FakeResponse([])


def run(coro):
    return asyncio.run(coro)


def all_buttons(markup):
    return [button for row in markup["inline_keyboard"] for button in row]


@pytest.mark.parametrize("command", [
    "/menu", "/start", "/dashboard", "/queue", "/job", "/customers",
    "/credits", "/health", "/report", "/ask",
])
def test_all_registered_parent_commands_parse(command):
    parsed, _ = ops.parse_command(command + " test")
    assert parsed == command


@pytest.mark.parametrize("command,subs", [
    ("/dashboard", ["today", "attention", "contractors", "workload", "revenue", "forecast"]),
    ("/queue", ["active", "waiting", "processing", "stuck", "failed", "held", "overruns", "quota", "deadletter"]),
    ("/job", ["trace", "diagnose", "chunks", "qa", "delivery", "credits", "history"]),
    ("/customers", ["all", "active", "at_risk", "low_credits", "on_hold", "repeat_issues"]),
    ("/credits", ["summary", "available", "reserved", "captured", "expiring", "drift", "overruns", "payments", "ledger"]),
    ("/health", ["all", "services", "quota", "incidents", "webhooks", "storage", "workers", "controls"]),
    ("/report", ["daily", "weekly", "contractors", "revenue", "credits", "sla", "failures", "ai_usage", "capacity"]),
])
def test_typed_subcommands_are_registered(command, subs):
    screen = command[1:]
    assert ops.SUBCOMMANDS[screen] == set(subs)


@pytest.mark.parametrize("screen,sub", [
    ("queue", "deadletter"), ("job", "chunks"),
    ("health", "workers"), ("health", "webhooks"),
    ("report", "ai_usage"), ("report", "capacity"),
])
def test_schema_pending_subcommands_degrade_without_query(screen, sub):
    client = FakeReadClient()
    text, _ = run(ops.resolve_screen(client, screen, sub=sub))
    assert ops.UNAVAILABLE in text
    assert client.calls == []


def test_dashboard_forecast_degrades_its_metric_but_keeps_next_best_actions():
    client = FakeReadClient([])
    text, _ = run(ops.resolve_screen(client, "dashboard", sub="forecast"))
    assert ops.UNAVAILABLE in text
    assert "Next Best Action:" in text
    assert len(client.calls) >= 3


def test_dashboard_today_filters_to_current_utc_day():
    client = FakeReadClient([])
    run(ops.resolve_screen(client, "dashboard", sub="today"))
    job_call = next(call for call in client.calls if call[1].endswith("/survey_jobs") and "created_at" in call[2])
    assert job_call[2]["created_at"].startswith("gte.")
    assert "and" in job_call[2]


def test_wallet_reconciliation_screen_uses_live_view_even_when_empty():
    client = FakeReadClient([])
    text, _ = run(ops.resolve_screen(client, "credits", sub="drift"))
    assert "No reconciliation row returned." in text
    assert client.calls[0][1].endswith("/v_wallet_reconciliation")


def test_menu_has_ten_phone_first_destinations_and_freshness():
    text, markup = run(ops.resolve_screen(FakeReadClient(), "menu"))
    assert "Owner Control Centre" in text
    assert "Checked:" in text
    assert len(all_buttons(markup)) == 13


def test_every_navigation_callback_is_64_bytes_or_less():
    for screen in ["dashboard", "job", "queue", "customers", "credits", "health", "report"]:
        markup = ops.navigation_keyboard(screen, page=2, pages=4)
        for button in all_buttons(markup):
            assert len(button["callback_data"].encode("utf-8")) <= 64
    labels = [b["text"] for b in all_buttons(ops.menu_keyboard())]
    assert len(labels) == 13
    assert {"Needs Attention", "Dashboard", "Job Queue", "Find a Job", "Contractors",
            "Credits & Payments", "System Health", "Reports", "Ask Ops AI", "Settings"}.issubset(set(labels))


def test_navigation_has_back_home_refresh_and_pagination():
    markup = ops.navigation_keyboard("queue", page=1, pages=3)
    labels = [b["text"] for b in all_buttons(markup)]
    assert "⬅️ Back" in labels
    assert "🏠 Home" in labels
    assert "🔄 Refresh" in labels
    assert "◀️ Prev" in labels
    assert "Next ▶️" in labels


def test_pagination_renders_five_items_and_freshness():
    rows = [{"job_id": f"job-{i}", "external_job_key": f"fd_{i:06d}",
             "status": "pending", "qa_flag": False, "updated_at": "2026-12-15T00:00:00Z"}
            for i in range(12)]
    client = FakeReadClient(rows)
    text, markup = run(ops.resolve_screen(client, "queue", sub="active", page=1))
    assert text.count("•") == 5
    assert "Checked:" in text
    assert any(b["text"] == "◀️ Prev" for b in all_buttons(markup))
    assert any(b["text"] == "Next ▶️" for b in all_buttons(markup))


def test_postgrest_projection_is_narrow_and_timeout_capped():
    client = FakeReadClient([])
    run(ops.fetch_rows(client, "survey_jobs", ops.JOB_SELECT, {"status": "eq.failed"}))
    method, url, params, timeout = client.calls[0]
    assert method == "GET"
    assert url.endswith("/survey_jobs")
    assert "select" in params and "attempt_count" in params["select"]
    assert "last_error" not in params["select"] and "sender_email" not in params["select"]
    assert params["limit"] == "50"
    assert timeout <= 8.0


def test_customer_detail_query_always_filters_exact_tenant_id():
    customer_id = "11111111-2222-4333-8444-555555555555"
    client = FakeReadClient([{"customer_id": customer_id, "company_name": "Tenant A"}])
    run(ops.resolve_screen(client, "customers", sub="all", argument=customer_id))
    params = client.calls[0][2]
    assert params["customer_id"] == f"eq.{customer_id}"
    assert "primary_email" not in params["select"]
    assert "contact_name" not in params["select"]


def test_customer_lookup_never_uses_unscoped_id_filter():
    customer_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    client = FakeReadClient([{"customer_id": customer_id, "company_name": "A"}])
    run(ops._query_customers(client, "all", customer_id))
    assert client.calls[0][2]["customer_id"] == f"eq.{customer_id}"


def test_universal_search_routes_stuck_jobs_and_exact_job_ids():
    client = FakeReadClient([])
    text, _ = run(ops.resolve_search(client, "stuck jobs"))
    assert "Queue" in text
    client = FakeReadClient([{"job_id": "11111111-2222-4333-8444-555555555555",
                              "external_job_key": "fd_123456", "status": "failed"}])
    text, _ = run(ops.resolve_search(client, "fd_123456"))
    assert "Job Detail" in text


def test_incident_id_search_uses_only_exact_incident_projection():
    incident_id = "11111111-2222-4333-8444-555555555555"
    client = FakeReadClient([])
    run(ops.resolve_search(client, incident_id))
    assert any(call[1].endswith("/incidents") for call in client.calls)


def test_advisor_returns_required_sections_and_never_guesses():
    answer = ops.advisor_answer("what is happening?", {"active_jobs": 3, "quota": None})
    for heading in ["Finding:", "Evidence:", "Impact:", "Recommended Fix:", "Action:", "Freshness:"]:
        assert heading in answer
    assert "quota" in answer
    assert "Unavailable" in answer


def test_ask_ops_ai_is_deterministic_and_schema_grounded():
    client = FakeReadClient([{"job_id": "1", "status": "processing"}])
    text, _ = run(ops.answer_ops_question(client, "How many jobs are active?"))
    assert "Finding:" in text
    assert "active_job_sample_count" in text
    assert "Checked:" in text


@pytest.mark.parametrize("outgoing_method", ["sendMessage", "editMessageText", "answerCallbackQuery"])
def test_all_telegram_outgoing_methods_recursively_scrub_pii(monkeypatch, outgoing_method):
    monkeypatch.setattr(main, "TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    captured = {}

    class OutboundClient:
        async def post(self, url, json, timeout):
            captured["payload"] = json
            return FakeResponse({"ok": True, "result": {"message_id": 9}})

    payload = {"chat_id": "123456", "text": "a.person@example.co.uk SW1A 1AA +44 7700 900123 sb_secret_abcdefghijklmnop"}
    run(main.telegram_api_request(OutboundClient(), outgoing_method, payload))
    rendered = repr(captured["payload"])
    for secret in ["a.person@example.co.uk", "SW1A 1AA", "+44 7700 900123", "sb_secret_"]:
        assert secret not in rendered


def test_message_not_modified_400_is_a_silent_noop(monkeypatch):
    monkeypatch.setattr(main, "TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")

    class NoChangeClient:
        async def post(self, url, json, timeout):
            return FakeResponse(status_code=400, text="Bad Request: message is not modified")

    assert run(main.telegram_api_request(NoChangeClient(), "editMessageText", {"text": "same"})) is None


def test_webhook_answers_callback_before_edit_and_uses_dedupe(monkeypatch):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, headers=None, json=None, timeout=None):
            events.append(("db_post", url))
            return FakeResponse([])
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    async def telegram(client, method, payload):
        events.append((method, payload))
        return {"message_id": 10}
    async def edit(client, chat_id, message_id, body, markup):
        events.append(("edit", message_id))
    async def audit(*args, **kwargs):
        events.append(("audit", kwargs.get("outcome")))
    async def screen(*args, **kwargs):
        return "Checked: 00:00:00 UTC", {"inline_keyboard": []}
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    monkeypatch.setattr(main, "_telegram_audit_action", audit)
    monkeypatch.setattr(main, "ops_callback_screen", screen)
    payload = {"update_id": 77, "callback_query": {"id": "cb1", "from": {"id": 123456}, "data": "v7:screen:menu:0",
               "message": {"message_id": 9, "chat": {"id": 123456}}}}
    run(main.telegram_webhook(payload, None, "secret"))
    methods = [e[0] for e in events if isinstance(e, tuple)]
    assert methods.index("answerCallbackQuery") < methods.index("edit")


@pytest.mark.parametrize("update_kind", ["message", "callback_query"])
def test_duplicate_update_ids_are_dropped_for_messages_and_callbacks(monkeypatch, update_kind):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, headers=None, json=None, timeout=None):
            return FakeResponse([])
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    async def duplicate(*args): return False
    monkeypatch.setattr(main, "claim_telegram_update", duplicate)
    async def telegram(*args): events.append("telegram")
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    payload = {"update_id": 88}
    if update_kind == "message":
        payload["message"] = {"text": "/menu", "chat": {"id": 123456}, "from": {"id": 123456}}
    else:
        payload["callback_query"] = {"id": "cb2", "from": {"id": 123456}, "data": "v7:screen:menu:0",
                                     "message": {"message_id": 1, "chat": {"id": 123456}}}
    result = run(main.telegram_webhook(payload, None, "secret"))
    assert result["duplicate"] is True
    assert events == (["telegram"] if update_kind == "callback_query" else [])


def test_write_callbacks_are_blocked_even_if_env_is_enabled(monkeypatch):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, headers=None, json=None, timeout=None):
            events.append(url)
            return FakeResponse([])
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    monkeypatch.setenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "true")
    async def telegram(*args): return None
    async def edit(*args): events.append("edited")
    async def audit(*args, **kwargs): events.append("audit")
    async def settings(*args, **kwargs): return "L2/L3 disabled", {"inline_keyboard": []}
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    monkeypatch.setattr(main, "_telegram_audit_action", audit)
    monkeypatch.setattr(main, "ops_resolve_screen", settings)
    payload = {"update_id": 89, "callback_query": {"id": "cb3", "from": {"id": 123456}, "data": "retry:fd_123456",
               "message": {"message_id": 2, "chat": {"id": 123456}}}}
    run(main.telegram_webhook(payload, None, "secret"))
    assert "edited" in events
    assert not any("survey_jobs" in str(event) or "process" in str(event) for event in events)


def test_scrubber_still_masks_sensitive_values_in_display_strings():
    value = scrub_text("person@example.com SW1A 1AA 07123 456789")
    assert "person@example.com" not in value
    assert "SW1A 1AA" not in value
    assert "07123 456789" not in value


@pytest.mark.parametrize("command,sub", [
    ("/dashboard", "forecast"), ("/queue", "deadletter"),
    ("/credits", "ledger"), ("/health", "workers"), ("/report", "ai_usage"),
    ("/customers", "on_hold"),
])
def test_typed_parent_subcommands_dispatch_to_expected_screen(monkeypatch, command, sub):
    captured = {}
    async def fake_screen(client, screen, sub="", argument="", page=0):
        captured.update({"screen": screen, "sub": sub, "argument": argument})
        return "screen", {"inline_keyboard": []}
    monkeypatch.setattr(main, "ops_resolve_screen", fake_screen)
    client = FakeReadClient()
    run(main._telegram_resolve_message(client, f"{command} {sub}"))
    assert captured["screen"] == command[1:]
    assert captured["sub"] == sub


def test_job_command_typed_subcommand_keeps_exact_job_id(monkeypatch):
    captured = {}
    async def fake_screen(client, screen, sub="", argument="", page=0):
        captured.update({"screen": screen, "sub": sub, "argument": argument})
        return "screen", {"inline_keyboard": []}
    monkeypatch.setattr(main, "ops_resolve_screen", fake_screen)
    run(main._telegram_resolve_message(FakeReadClient(), "/job fd_ABC123 trace"))
    assert captured == {"screen": "job", "sub": "trace", "argument": "fd_ABC123"}


def test_masked_customer_suffix_never_opens_a_tenant_from_a_capped_sample():
    client = FakeReadClient([{"customer_id": "11111111-2222-4333-8444-555555abcdef",
                              "company_name": "Do Not Open"}])
    text, _ = run(ops.resolve_search(client, "…abcdef"))
    assert "full customer UUID" in text
    assert "Do Not Open" not in text
    assert not any(call[1].endswith("/customers") for call in client.calls)


def test_rendered_screen_stays_within_telegram_character_limit():
    text, _ = ops._screen("Large screen", ["x" * 10000], "menu")
    assert len(text) <= 4096


def test_every_screen_contains_checked_timestamp_and_navigation():
    client = FakeReadClient([])
    for screen in ["menu", "find", "settings", "ask", "queue", "attention", "dashboard",
                   "customers", "credits", "health", "report"]:
        text, markup = run(ops.resolve_screen(client, screen))
        assert "Checked:" in text, screen
        labels = [b["text"] for b in all_buttons(markup)]
        assert "⬅️ Back" in labels and "🏠 Home" in labels and "🔄 Refresh" in labels, screen


def test_callback_navigation_preserves_typed_subcommand_across_pages():
    client = FakeReadClient([{"job_id": str(i), "external_job_key": f"fd_{i:06d}",
                              "status": "failed", "qa_flag": False, "updated_at": "2026-12-15"}
                             for i in range(12)])
    _, markup = run(ops.resolve_screen(client, "queue", sub="failed"))
    next_button = next(b for b in all_buttons(markup) if b["text"] == "Next ▶️")
    text, _ = run(ops.callback_screen(client, next_button["callback_data"]))
    assert "Job Queue · failed" in text


def test_callback_data_contains_no_dynamic_job_or_tenant_identifier():
    token = ops.callback_data("queue", 0, "screen")
    assert "fd_" not in token
    assert "customer_id" not in token
    assert len(token.encode("utf-8")) <= 64



def test_customers_at_risk_and_repeat_issues_use_redacted_exception_projection():
    client = FakeReadClient([])
    run(ops.resolve_screen(client, "customers", sub="at_risk"))
    call = client.calls[0]
    assert call[1].endswith("/exceptions_and_alerts")
    assert call[2]["select"] == "alert_id,customer_id,severity,source_type,resolution_status,created_at"
    assert "error_summary" not in call[2]["select"]


def test_customer_on_hold_and_low_credit_filters_are_schema_backed():
    for sub, key, value in [("on_hold", "account_status", "eq.on_hold"),
                            ("low_credits", "credit_balance", "lte.0")]:
        client = FakeReadClient([])
        run(ops.resolve_screen(client, "customers", sub=sub))
        assert client.calls[0][2][key] == value


def test_job_and_credit_overrun_views_use_verified_goodwill_field():
    client = FakeReadClient([])
    run(ops.resolve_screen(client, "queue", sub="overruns"))
    assert client.calls[0][2]["goodwill_absorbed_credits"] == "gt.0"
    client = FakeReadClient([])
    run(ops.resolve_screen(client, "credits", sub="overruns"))
    assert any(call[2].get("goodwill_absorbed_credits") == "gt.0" for call in client.calls)


def test_opaque_callback_data_is_short_and_does_not_encode_screen_identifiers():
    token = ops.callback_data("queue", 1, "page", sub="failed")
    assert token.startswith("o:")
    assert len(token.encode("utf-8")) <= 64
    assert "failed" not in token and "queue" not in token
    assert ops.callback_action(token) == "page"


def test_job_chunk_and_ai_usage_views_remain_schema_pending():
    for screen, sub in [("job", "chunks"), ("report", "ai_usage"), ("health", "workers")]:
        text, _ = run(ops.resolve_screen(FakeReadClient([]), screen, sub=sub))
        assert ops.UNAVAILABLE in text


def test_legacy_compliance_job_fallback_uses_only_live_legacy_columns():
    class LegacyOnlyClient(FakeReadClient):
        async def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, params, timeout))
            if url.endswith("/survey_jobs"):
                return FakeResponse([], status_code=200)
            if url.endswith("/compliance_jobs"):
                return FakeResponse([{"job_id": "fd_ABC123", "status": "processing", "attempt_count": 2}])
            return FakeResponse([])
    client = LegacyOnlyClient()
    rows = run(ops._query_jobs(client, "job", "fd_ABC123"))
    assert rows[0]["job_id"] == "fd_ABC123"
    legacy_call = [call for call in client.calls if call[1].endswith("/compliance_jobs")][0]
    assert legacy_call[2]["job_id"] == "eq.fd_ABC123"
    assert "sender_email" not in legacy_call[2]["select"]
    assert "gmail_thread_id" not in legacy_call[2]["select"]


def test_customer_detail_related_reads_all_retain_exact_tenant_filter():
    customer_id = "11111111-2222-4333-8444-555555555555"
    client = FakeReadClient([{"customer_id": customer_id, "company_name": "Tenant A"}])
    run(ops.resolve_screen(client, "customers", sub="all", argument=customer_id))
    customer_reads = [call for call in client.calls if call[1].endswith(("/customers", "/survey_jobs", "/credit_lots"))]
    assert customer_reads
    for call in customer_reads:
        assert call[2]["customer_id"] == f"eq.{customer_id}"


def test_ops_alert_card_has_no_dynamic_job_callback_or_retry_button(monkeypatch):
    captured = {}
    async def telegram(client, method, payload):
        captured.update({"method": method, "payload": payload})
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    run(main._send_ops_telegram(
        object(),
        {"job_id": "fd_SECRET999", "event_code": "STUCK_JOB", "severity": "CRITICAL"},
        {"cause": "safe cause", "owner_action": "safe action", "client_holding_note": "safe note", "tier": 1},
    ))
    buttons = [button for row in captured["payload"]["reply_markup"]["inline_keyboard"] for button in row]
    assert all(len(button["callback_data"].encode("utf-8")) <= 64 for button in buttons)
    assert all("fd_SECRET999" not in button["callback_data"] for button in buttons)
    assert not any(button["text"].lower() == "retry" for button in buttons)
    assert any(button["text"].startswith("Ack") for button in buttons)


def test_dashboard_includes_deterministic_next_best_action_section():
    client = FakeReadClient([])
    text, _ = run(ops.resolve_screen(client, "dashboard", sub="today"))
    assert "Next Best Action:" in text
    assert "No priority items found" in text


def test_exact_job_key_with_stuck_substring_precedes_keyword_routing():
    class ExactJobClient(FakeReadClient):
        async def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, params, timeout))
            if url.endswith("/survey_jobs"):
                return FakeResponse([{"job_id": "job-1", "external_job_key": "fd_stuck123",
                                      "status": "failed", "qa_flag": False}])
            return FakeResponse([])
    client = ExactJobClient()
    text, _ = run(ops.resolve_search(client, "fd_stuck123"))
    assert "Job Detail" in text
    assert any(call[2].get("external_job_key") == "eq.fd_stuck123"
               for call in client.calls if call[1].endswith("/survey_jobs"))


def test_full_customer_uuid_search_uses_exact_customer_id_filter():
    customer_id = "11111111-2222-4333-8444-555555555555"
    class ExactTenantClient(FakeReadClient):
        async def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, params, timeout))
            if url.endswith("/customers") and params.get("customer_id") == f"eq.{customer_id}":
                return FakeResponse([{"customer_id": customer_id, "company_name": "Exact Tenant"}])
            return FakeResponse([])
    client = ExactTenantClient()
    text, _ = run(ops.resolve_search(client, customer_id))
    assert "Exact Tenant" in text
    customer_reads = [c for c in client.calls if c[1].endswith("/customers")]
    assert customer_reads and all(c[2].get("customer_id") == f"eq.{customer_id}" for c in customer_reads)


def test_callback_context_keeps_job_a_separate_from_job_b_and_refreshes_exact_customer():
    client = FakeReadClient([{"job_id": "job-1", "external_job_key": "fd_JOBAAA1",
                              "status": "processing", "delivery_mode": "draft"}])
    _, job_a_markup = run(ops.resolve_screen(client, "job", argument="fd_JOBAAA1"))
    delivery_token = next(b["callback_data"] for b in all_buttons(job_a_markup) if b["text"] == "Delivery")
    run(ops.resolve_screen(client, "job", argument="fd_JOBBBB2"))
    run(ops.callback_screen(client, delivery_token))
    last_job_read = next(c for c in reversed(client.calls) if c[1].endswith("/survey_jobs"))
    assert last_job_read[2]["external_job_key"] == "eq.fd_JOBAAA1"

    customer_a = "11111111-2222-4333-8444-555555555555"
    customer_b = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    _, customer_markup = run(ops.resolve_screen(client, "customers", sub="all", argument=customer_a))
    refresh_token = next(b["callback_data"] for b in all_buttons(customer_markup) if b["text"] == "🔄 Refresh")
    run(ops.resolve_screen(client, "customers", sub="all", argument=customer_b))
    run(ops.callback_screen(client, refresh_token))
    last_customer_read = next(c for c in reversed(client.calls) if c[1].endswith("/customers"))
    assert last_customer_read[2]["customer_id"] == f"eq.{customer_a}"


def test_callback_restart_simulation_returns_explicit_expiry_message_and_home_keyboard():
    old_button = ops.callback_data("job", action="sub", sub="delivery", argument="fd_OLD1234")
    ops._CALLBACK_CONTEXT.clear()
    text, markup = run(ops.callback_screen(FakeReadClient(), old_button))
    assert "This button expired after a server restart" in text
    labels = [b["text"] for b in all_buttons(markup)]
    assert "🏠 Home" in labels and "🔄 Refresh" in labels


def test_failed_supabase_job_reads_are_not_reported_as_empty():
    class BrokenReadClient(FakeReadClient):
        async def get(self, *args, **kwargs):
            raise TimeoutError("Supabase read timed out")
    with pytest.raises(RuntimeError, match="reads failed|read failed"):
        run(ops._query_jobs(BrokenReadClient(), "active"))


def test_stuck_query_includes_completed_jobs_with_overdue_missing_drafts():
    client = FakeReadClient([])
    run(ops._query_jobs(client, "stuck"))
    legacy = next(c for c in client.calls if c[1].endswith("/compliance_jobs"))
    assert "status.eq.completed" in legacy[2]["or"]
    assert "draft_created_at.is.null" in legacy[2]["or"]
    assert "draft_created_at" in legacy[2]["select"]
    assert "draft_status" in legacy[2]["select"]


def test_overrun_projection_includes_absorbed_goodwill_credits():
    assert "goodwill_absorbed_credits" in ops.JOB_SELECT


def test_telegram_audit_action_returns_true_only_after_success(monkeypatch):
    class AuditResponse:
        def raise_for_status(self):
            return None
    class AuditClient:
        async def post(self, *args, **kwargs):
            return AuditResponse()
    assert run(main._telegram_audit_action(AuditClient(), "123", "CALLBACK_ACK", "subject_ref=abc")) is True

    class FailedAuditResponse:
        def raise_for_status(self):
            raise RuntimeError("database rejected insert")
    class FailedAuditClient:
        async def post(self, *args, **kwargs):
            return FailedAuditResponse()
    assert run(main._telegram_audit_action(FailedAuditClient(), "123", "CALLBACK_ACK", "subject_ref=abc")) is False


@pytest.mark.parametrize("audit_ok,expected", [
    (True, "Acknowledgement recorded"),
    (False, "Acknowledgement audit write failed"),
])
def test_incident_ack_preserves_original_alert_and_reports_audit_result(monkeypatch, audit_ok, expected):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    async def telegram(client, method, payload):
        events.append((method, payload))
        return {"ok": True}
    async def audit(client, chat_id, command, args="", outcome="viewed"):
        events.append(("audit", args))
        return audit_ok
    async def send(client, chat_id, message, reply_markup=None):
        events.append(("send", message))
    async def edit(*args, **kwargs):
        events.append(("edit", args))
    async def menu(client, screen, *args, **kwargs):
        return "Owner Control Centre", {"inline_keyboard": []}
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_audit_action", audit)
    monkeypatch.setattr(main, "_telegram_send_command", send)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    monkeypatch.setattr(main, "ops_resolve_screen", menu)
    subject_ref = "0123456789abcdef0123456789abcdef"
    token = ops.callback_data("attention", action="ack", origin="incident_alert", subject_ref=subject_ref)
    payload = {"update_id": 99, "callback_query": {
        "id": "callback-99", "from": {"id": 123456}, "data": token,
        "message": {"message_id": 42, "chat": {"id": 123456}},
    }}
    result = run(main.telegram_webhook(payload, None, "secret"))
    sent = [event[1] for event in events if event[0] == "send"]
    assert sent and expected in sent[0]
    assert not any(event[0] == "edit" for event in events)
    audit_args = next(event[1] for event in events if event[0] == "audit")
    assert "subject_ref=" + subject_ref in audit_args
    assert "telegram_message_id=42" in audit_args
    assert result["audit_recorded"] is audit_ok


def test_incident_open_control_centre_sends_new_message_not_edit(monkeypatch):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    async def telegram(client, method, payload): events.append(method)
    async def audit(*args, **kwargs): return True
    async def send(*args, **kwargs): events.append("send")
    async def edit(*args, **kwargs): events.append("edit")
    async def menu(*args, **kwargs): return "Owner Control Centre", {"inline_keyboard": []}
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_audit_action", audit)
    monkeypatch.setattr(main, "_telegram_send_command", send)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    monkeypatch.setattr(main, "ops_resolve_screen", menu)
    token = ops.callback_data("menu", origin="incident_alert", subject_ref="deadbeef")
    payload = {"update_id": 100, "callback_query": {
        "id": "callback-100", "from": {"id": 123456}, "data": token,
        "message": {"message_id": 43, "chat": {"id": 123456}},
    }}
    run(main.telegram_webhook(payload, None, "secret"))
    assert "send" in events and "edit" not in events


def test_write_action_env_false_is_explicitly_fail_closed_in_webhook(monkeypatch):
    events = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    monkeypatch.setenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "false")
    async def telegram(client, method, payload): events.append(method)
    async def audit(client, chat_id, command, args="", outcome="viewed"): events.append(outcome); return True
    async def edit(*args, **kwargs): events.append("edited")
    async def settings(*args, **kwargs): return "L2/L3 disabled", {"inline_keyboard": []}
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_audit_action", audit)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    monkeypatch.setattr(main, "ops_resolve_screen", settings)
    payload = {"update_id": 101, "callback_query": {
        "id": "callback-101", "from": {"id": 123456}, "data": "retry:fd_ABC123",
        "message": {"message_id": 44, "chat": {"id": 123456}},
    }}
    run(main.telegram_webhook(payload, None, "secret"))
    assert "blocked_write_gate_closed" in events
    assert "edited" in events


def test_stuck_screen_labels_completed_jobs_with_overdue_missing_drafts():
    class OverdueDraftClient(FakeReadClient):
        async def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, params, timeout))
            if url.endswith("/survey_jobs"):
                return FakeResponse([])
            if url.endswith("/compliance_jobs"):
                return FakeResponse([{
                    "job_id": "fd_DRAFT123", "status": "completed",
                    "draft_status": "pending", "draft_created_at": None,
                    "updated_at": "2026-12-16T00:00:00Z",
                }])
            return FakeResponse([])
    text, _ = run(ops.resolve_screen(OverdueDraftClient(), "queue", sub="stuck"))
    assert "overdue Gmail draft" in text
    assert "draft_created_at missing" in text


def test_credits_overrun_screen_reads_absorbed_credit_jobs_without_credit_lot_dependency():
    class OverrunClient(FakeReadClient):
        async def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, params, timeout))
            if url.endswith("/survey_jobs"):
                return FakeResponse([{
                    "job_id": "job-overrun", "external_job_key": "fd_OVERRUN1",
                    "status": "completed", "goodwill_absorbed_credits": 3,
                }])
            return FakeResponse([])
    client = OverrunClient()
    text, _ = run(ops.resolve_screen(client, "credits", sub="overruns"))
    assert "absorbed credits 3" in text
    assert not any(call[1].endswith("/credit_lots") for call in client.calls)


def test_webhook_after_restart_replies_with_expired_button_instead_of_http_500(monkeypatch):
    sent = []
    edited = []
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setattr(main, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(main, "claim_telegram_update", lambda *a: asyncio.sleep(0, result=True))
    async def telegram(client, method, payload): return {"ok": True}
    async def send(client, chat_id, message, reply_markup=None): sent.append((message, reply_markup))
    async def edit(*args, **kwargs): edited.append((args, kwargs))
    monkeypatch.setattr(main, "telegram_api_request", telegram)
    monkeypatch.setattr(main, "_telegram_send_command", send)
    monkeypatch.setattr(main, "_telegram_edit_command", edit)
    old_button = ops.callback_data("job", action="sub", sub="history", argument="fd_OLD1234")
    ops._CALLBACK_CONTEXT.clear()
    payload = {"update_id": 102, "callback_query": {
        "id": "callback-restart-102", "from": {"id": 123456}, "data": old_button,
        "message": {"message_id": 45, "chat": {"id": 123456}},
    }}
    result = run(main.telegram_webhook(payload, None, "secret"))
    assert result == {"ok": True, "callback_expired": True}
    assert sent and "This button expired after a server restart" in sent[0][0]
    assert not edited


def test_shared_telegram_chat_does_not_authorize_non_owner_user(monkeypatch):
    audit_posts = []
    class AuditResponse:
        def raise_for_status(self): return None
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, **kwargs):
            audit_posts.append(url)
            return AuditResponse()
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("TELEGRAM_OWNER_USER_ID", "123456")
    payload = {"message": {
        "chat": {"id": -100123456}, "from": {"id": 999999}, "text": "/customers"
    }}
    result = run(main.telegram_webhook(payload, None, "secret"))
    assert result == {"ok": True}
    assert audit_posts and audit_posts[0].endswith("/telegram_audit_log")


def test_webhook_shows_read_error_unverified_instead_of_empty_results(monkeypatch):
    sent = []
    class AuditResponse:
        def raise_for_status(self): return None
    class FakeHttpClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def get(self, *args, **kwargs):
            raise TimeoutError("Supabase read timeout")
        async def post(self, *args, **kwargs): return AuditResponse()
    monkeypatch.setattr(main.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(main, "valid_webhook_secret", lambda *a: True)
    monkeypatch.setattr(main, "owner_chat_allowed", lambda *a: True)
    monkeypatch.setattr(main, "rate_limit_allowed", lambda *a: True)
    monkeypatch.setattr(main, "TELEGRAM_CHAT_ID", "123456")
    monkeypatch.delenv("TELEGRAM_OWNER_USER_ID", raising=False)
    async def send(client, chat_id, message, reply_markup=None): sent.append(message)
    monkeypatch.setattr(main, "_telegram_send_command", send)
    payload = {"message": {
        "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/queue active"
    }}
    result = run(main.telegram_webhook(payload, None, "secret"))
    assert result == {"ok": True}
    assert sent and "Read error — result unverified" in sent[0]
    assert "No empty result was assumed" in sent[0]


def test_queue_failed_uses_newest_first_legacy_order():
    client = FakeReadClient([])
    run(ops._query_jobs(client, "failed"))
    legacy = next(call for call in client.calls if call[1].endswith("/compliance_jobs"))
    assert legacy[2]["status"] == "eq.failed"
    assert legacy[2]["order"] == "updated_at.desc"


def test_queue_deadletter_queries_quarantined_newest_first():
    rows = [{"job_id": f"dead-{i}", "status": "quarantined", "updated_at": f"2026-12-29T00:0{i}:00Z"} for i in range(7)]
    client = FakeReadClient(rows)
    text, _ = run(ops.resolve_screen(client, "queue", sub="deadletter", page=1))
    call = next(call for call in client.calls if call[1].endswith("/compliance_jobs"))
    assert call[2]["status"] == "eq.quarantined"
    assert call[2]["order"] == "updated_at.desc"
    assert text.count("•") == 2

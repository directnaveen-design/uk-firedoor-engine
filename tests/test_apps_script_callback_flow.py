import asyncio

import httpx
import main


def test_apps_script_callback_success_confirms_delivery(monkeypatch):
    captured = {}
    async def record(client, job_id, delivery_status="delivered", gmail_draft_id=None):
        captured["recorded_status"] = delivery_status
        captured["gmail_draft_id"] = gmail_draft_id
        return True

    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")
    monkeypatch.setattr(main, "_record_delivery_success_nonfatal", record)

    def handler(request):
        captured["payload"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True, "draft_id": "gmail-draft-ready-001", "draft_type": "client_reply", "delivery_status": "drafted"})

    async def run():
        state = {"confirmed": False}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await main.deliver_success_callback(
                client, {"job_id": "fd_callback_success"}, delivery_state=state
            )
        return result, state

    (ok, code, _preview), state = asyncio.run(run())
    assert ok is True
    assert code == 200
    assert state["confirmed"] is True
    assert captured["recorded_status"] == "drafted"
    assert captured["gmail_draft_id"] == "gmail-draft-ready-001"
    assert state["acknowledgement"]["draft_id"] == "gmail-draft-ready-001"


def test_apps_script_callback_http_error_returns_unconfirmed_without_unbound_local(monkeypatch):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503, text="unavailable"))
        ) as client:
            return await main.deliver_success_callback(client, {"job_id": "fd_callback_http_error"})

    ok, code, _preview = asyncio.run(run())
    assert ok is False
    assert code == 503


def test_apps_script_callback_timeout_and_unexpected_exception_are_nonfatal(monkeypatch):
    class BrokenClient:
        async def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("callback timed out")

    class UnexpectedClient:
        async def post(self, *args, **kwargs):
            raise RuntimeError("synthetic callback transport failure")

    async def run():
        timed_out = await main.deliver_success_callback(
            BrokenClient(), {"job_id": "fd_callback_timeout"}
        )
        unexpected = await main.deliver_success_callback(
            UnexpectedClient(), {"job_id": "fd_callback_exception"}
        )
        return timed_out, unexpected

    timed_out, unexpected = asyncio.run(run())
    assert timed_out[0] is False and timed_out[1] == 0
    assert unexpected[0] is False and unexpected[1] == 0


def test_quote_blocked_hold_callback_sends_review_payload_and_preserves_held_state(monkeypatch):
    captured = {}
    async def record(client, job_id, delivery_status="delivered", gmail_draft_id=None):
        captured["recorded_status"] = delivery_status
        captured["gmail_draft_id"] = gmail_draft_id
        return True

    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")
    monkeypatch.setattr(main, "_record_delivery_success_nonfatal", record)

    def handler(request):
        import json
        captured["payload"] = json.loads(request.read())
        return httpx.Response(200, json={"ok": True, "draft_id": "gmail-draft-hold-001", "draft_type": "admin_triage", "delivery_status": "held"})

    payload = {
        "job_id": "fd_callback_hold",
        "event_type": "delivery_success",
        "status": "completed",
        "delivery_status": "held",
        "release_state": "QUOTE_BLOCKED",
        "quote_blocked": True,
        "needs_review": True,
        "total_surveyed": 10,
        "failed_count": 5,
        "passed_count": 2,
        "no_access_count": 1,
        "not_inspected_count": 1,
        "excluded_count": 1,
        "reasons": ["Unmapped material specification requires manual review."],
        "auto_send_enabled": False,
        "delivery_mode": "DRAFT_ONLY",
    }

    async def run():
        state = {"confirmed": False}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await main.deliver_success_callback(client, payload, delivery_state=state)
        return result, state

    (ok, code, _preview), state = asyncio.run(run())
    assert ok is True and code == 200
    assert state["confirmed"] is True
    assert captured["payload"]["release_state"] == "QUOTE_BLOCKED"
    assert captured["payload"]["quote_blocked"] is True
    assert captured["payload"]["delivery_status"] == "held"
    assert captured["payload"]["auto_send_enabled"] is False
    assert captured["recorded_status"] == "held"
    assert captured["gmail_draft_id"] == "gmail-draft-hold-001"


def test_callback_rejects_missing_draft_id_and_skipped_true(monkeypatch):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")

    async def run(body):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=body)
        )) as client:
            return await main.post_callback_with_retry(
                client, {"job_id": "fd_callback_contract"}
            )

    missing_id = asyncio.run(run({"ok": True}))
    skipped = asyncio.run(run({
        "ok": True, "draft_id": "draft-skipped", "skipped": True,
        "draft_type": "client_reply",
    }))
    wrong_type = asyncio.run(run({
        "ok": True, "draft_id": "draft-wrong-type", "draft_type": "admin_triage",
    }))
    assert missing_id[0] is False
    assert skipped[0] is False
    assert wrong_type[0] is False


def test_callback_valid_ack_persists_gmail_draft_id_and_drafted_status(monkeypatch):
    captured = {}
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")

    async def record(client, job_id, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(main, "update_job_status", record)

    def handler(request):
        return httpx.Response(200, json={
            "ok": True, "draft_id": "gmail-draft-valid-123",
            "draft_type": "client_reply", "delivery_status": "drafted",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.deliver_success_callback(
                client,
                {"job_id": "fd_callback_drafted", "delivery_status": "pending_callback", "release_state": "READY"},
                delivery_state={},
            )

    ok, code, _ = asyncio.run(run())
    assert ok is True and code == 200
    assert captured["gmail_draft_id"] == "gmail-draft-valid-123"
    assert captured["delivery_status"] == "drafted"


def test_hold_ack_persists_admin_triage_draft_and_held_status(monkeypatch):
    captured = {}
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")

    async def record(client, job_id, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(main, "update_job_status", record)

    def handler(request):
        return httpx.Response(200, json={
            "ok": True, "draft_id": "gmail-draft-admin-456",
            "draft_type": "admin_triage", "delivery_status": "held",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.deliver_success_callback(
                client,
                {"job_id": "fd_callback_held", "delivery_status": "held", "release_state": "QUOTE_BLOCKED"},
                delivery_state={},
            )

    ok, code, _ = asyncio.run(run())
    assert ok is True and code == 200
    assert captured["gmail_draft_id"] == "gmail-draft-admin-456"
    assert captured["delivery_status"] == "held"

import json

import pytest

import httpx
import main


def test_safe_error_summary_extracts_only_postgrest_metadata_without_payload_or_pii():
    secret = "SENSITIVE_SENTINEL"
    request = httpx.Request("PATCH", "https://db.example/rest/v1/compliance_jobs?credential-sentinel=VALUE")
    response = httpx.Response(
        400,
        request=request,
        json={
            "code": "PGRST204",
            "message": "Column not found",
            "details": "Rejected content",
            "hint": "Apply schema migration",
            "payload": f"private payload {secret}",
        },
    )
    summary = main.safe_error_summary(httpx.HTTPStatusError("bad request", request=request, response=response))
    parsed = json.loads(summary)
    assert parsed["status_code"] == 400
    assert parsed["code"] == "PGRST204"
    assert parsed["message"] == "Column not found"
    assert len(parsed["details"]) <= 300
    assert len(parsed["hint"]) <= 300
    assert secret not in summary
    assert "private payload" not in summary
    assert "credential-sentinel" not in summary
    assert "payload" not in parsed


def test_permanent_db_write_error_classifier_keeps_transient_statuses_retryable():
    def error(status, code=None):
        request = httpx.Request("PATCH", "https://db.example/rest/v1/compliance_jobs")
        payload = {"code": code} if code else {"message": "temporary"}
        response = httpx.Response(status, request=request, json=payload)
        return httpx.HTTPStatusError("database write failed", request=request, response=response)

    assert main.is_permanent_db_write_error(error(400), "UPDATE_DB_COMPLETED")
    assert main.is_permanent_db_write_error(error(422), "UPDATE_DB_COMPLETED")
    assert main.is_permanent_db_write_error(error(400, "PGRST204"), "UPDATE_DB_COMPLETED")
    assert main.is_permanent_db_write_error(error(400, "23505"), "UPDATE_DB_COMPLETED")
    assert not main.is_permanent_db_write_error(error(408), "UPDATE_DB_COMPLETED")
    assert not main.is_permanent_db_write_error(error(429), "UPDATE_DB_COMPLETED")
    assert not main.is_permanent_db_write_error(error(503), "UPDATE_DB_COMPLETED")
    assert not main.is_permanent_db_write_error(httpx.ReadTimeout("timeout"), "UPDATE_DB_COMPLETED")


def test_permanent_db_400_quarantines_and_sends_failure_callback_once(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    patches = []
    callbacks = []

    async def update(_client, job_id, payload):
        patches.append((job_id, dict(payload)))

    async def callback(_client, payload, attempts=3, timeout=30.0):
        callbacks.append(dict(payload))
        return True, 200, "ok"

    monkeypatch.setattr(main, "update_job_status", update)
    monkeypatch.setattr(main, "post_callback_with_retry", callback)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "test-only-secret-value")
    job = SimpleNamespace(job_id="fd_test_pr1_400", gmail_thread_id="thread-test", sender_email="sender-test")

    result = asyncio.run(main.persist_job_failure(
        object(), job, "UPDATE_DB_COMPLETED", "HTTP 400 schema mismatch", True
    ))

    assert result is True
    assert len(callbacks) == 1
    assert patches[0][1]["status"] == "quarantined"
    assert patches[0][1]["delivery_status"] == "callback_failed"
    assert set(patches[0][1]) == {"status", "delivery_status", "error_message"}
    assert callbacks[0]["event_type"] == "job_failed"
    assert callbacks[0]["release_required"] is True
    assert callbacks[0]["status"] == "failed"


@pytest.mark.parametrize("status_code", [429, 503])
def test_transient_db_errors_keep_failed_retry_state_and_failure_callback(status_code, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    patches = []
    callbacks = []

    async def update(_client, job_id, payload):
        patches.append(dict(payload))

    async def callback(_client, payload, attempts=3, timeout=30.0):
        callbacks.append(dict(payload))
        return False, status_code, "temporary"

    monkeypatch.setattr(main, "update_job_status", update)
    monkeypatch.setattr(main, "post_callback_with_retry", callback)
    job = SimpleNamespace(job_id="fd_test_pr1_retry", gmail_thread_id="thread-test", sender_email="sender-test")

    asyncio.run(main.persist_job_failure(
        object(), job, "UPDATE_DB_COMPLETED", f"HTTP {status_code}", False
    ))

    assert patches[0]["status"] == "failed"
    assert patches[0]["delivery_status"] == "pending_callback"
    assert callbacks[0]["event_type"] == "job_failed"
    assert callbacks[0]["release_required"] is True

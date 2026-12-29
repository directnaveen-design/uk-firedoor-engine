import json

import httpx
import main


def test_safe_error_summary_extracts_only_postgrest_metadata_without_payload_or_pii():
    secret = "resident@example.invalid"
    request = httpx.Request("PATCH", "https://db.example/rest/v1/compliance_jobs?apikey=query-secret")
    response = httpx.Response(
        400,
        request=request,
        json={
            "code": "PGRST204",
            "message": "Column not found",
            "details": f"Rejected content for {secret}",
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
    assert "query-secret" not in summary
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

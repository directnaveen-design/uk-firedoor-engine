"""Focused unit tests for PR #40 live Supabase & Apps Script integration fixes."""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

import main


# ---------------------------------------------------------------------------
# 1. post_callback_with_retry — explicit job_failed acknowledgement
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ack_body", [
    {"ok": True, "handled": "failed_recorded"},
    {"ok": True, "state": "FAILED"},
    {"ok": True, "handled": "failed_recorded", "state": "FAILED"},
])
def test_job_failed_callback_accepts_explicit_ack_without_draft_id(monkeypatch, ack_body):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")
    ack: dict = {}

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=ack_body))
        ) as client:
            return await main.post_callback_with_retry(
                client,
                {"job_id": "fd_fail_ack1", "event_type": "job_failed", "delivery_status": "failed"},
                acknowledgement=ack,
            )

    ok, code, _preview = asyncio.run(run())
    assert ok is True and code == 200
    assert ack["draft_id"] is None


def test_job_failed_still_rejects_empty_ok_or_skipped(monkeypatch):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://example.test/callback")

    async def run(body, event_type):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=body))
        ) as client:
            return await main.post_callback_with_retry(
                client,
                {"job_id": "fd_fail_rej1", "event_type": event_type},
            )

    assert asyncio.run(run({"ok": True}, "job_failed"))[0] is False
    assert asyncio.run(run({"ok": True, "handled": "failed_recorded", "skipped": True}, "job_failed"))[0] is False
    # READY / HOLD draft deliveries MUST still require a non-empty draft_id.
    assert asyncio.run(run({"ok": True, "handled": "failed_recorded"}, "delivery_success"))[0] is False
    assert asyncio.run(run({"ok": True, "state": "FAILED"}, "delivery_success"))[0] is False


# ---------------------------------------------------------------------------
# 2. Supabase schema compatibility (contractor_profiles / customer_rate_cards / compliance_jobs)
# ---------------------------------------------------------------------------

def test_fetch_customer_rate_card_schema_fallbacks_and_vat_mode(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-key")
    cust = "00000000-0000-4000-8000-000000000099"
    seen_selects: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sel = req.url.params.get("select", "")
        seen_selects.append(sel)
        if "customer_rate_cards" in req.url.path:
            if "pack_rule" in sel:
                return httpx.Response(400, json={"code": "42703", "message": "column customer_rate_cards.pack_rule does not exist"})
            return httpx.Response(200, json=[{
                "customer_id": cust, "canonical_sku": "CLOSER_OH_EN3", "description": "Closer",
                "unit": "Each", "unit_material_rate_gbp": "45.00", "labour_minutes": 30,
                "active": True, "confirmed_at": "2026-12-01T00:00:00Z",
            }])
        if "contractor_profiles" in req.url.path:
            if "vat_treatment" in sel:
                return httpx.Response(400, json={"code": "42703", "message": "column contractor_profiles.vat_treatment does not exist"})
            return httpx.Response(200, json=[{
                "customer_id": cust, "hourly_rate": "60.00", "material_markup": "0.10",
                "vat_rate": "0.20", "vat_mode": "standard", "site_fee": "0.00",
                "active": True, "confirmed_at": "2026-12-01T00:00:00Z",
            }])
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.fetch_customer_rate_card(client, cust)

    rows, profile = asyncio.run(run())
    assert rows == [], "Missing pack columns must fail closed rather than return unpriced legacy rows"
    assert profile is not None and profile["vat_treatment"] == "standard"
    assert any("pack_rule" in s for s in seen_selects)
    assert any("vat_treatment" in s for s in seen_selects)


def test_fetch_customer_rate_card_never_equates_exempt_to_not_vat_registered(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-key")
    cust = "00000000-0000-4000-8000-000000000088"

    def handler(req: httpx.Request) -> httpx.Response:
        if "customer_rate_cards" in req.url.path:
            return httpx.Response(200, json=[{
                "customer_id": cust, "canonical_sku": "SEAL_INT", "pack_rule": None, "pack_size": None,
                "unit_material_rate_gbp": "12.00", "labour_minutes": 15,
                "active": True, "confirmed_at": "2026-12-01T00:00:00Z",
            }])
        return httpx.Response(200, json=[{
            "customer_id": cust, "hourly_rate": "60.00", "material_markup": "0.10",
            "vat_rate": "0.00", "vat_treatment": None, "vat_mode": "exempt", "site_fee": "0.00",
            "active": True, "confirmed_at": "2026-12-01T00:00:00Z",
        }])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.fetch_customer_rate_card(client, cust)

    rows, profile = asyncio.run(run())
    assert len(rows) == 1
    assert profile is not None
    assert profile.get("vat_treatment") == "exempt"
    assert profile.get("vat_treatment") != "not_vat_registered"
    assert profile.get("vat_treatment") != "standard"


def test_fetch_parent_job_state_schema_fallback_and_distinct_hashes(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-key")

    def handler(req: httpx.Request) -> httpx.Response:
        sel = req.url.params.get("select", "")
        if "credits_charged" in sel or "pdf_sha256," in sel:
            return httpx.Response(400, json={"code": "42703", "message": "column compliance_jobs.credits_charged does not exist"})
        return httpx.Response(200, json=[{
            "job_id": "fd_parent01", "customer_id": "cust-1", "status": "completed",
            "delivery_status": "held", "release_state": "QUOTE_BLOCKED",
            "quote_blocked": True, "output_pdf_sha256": "out_hash_123",
        }])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.fetch_parent_job_state(client, "fd_parent01")

    row = asyncio.run(run())
    assert row is not None and not row.get("_lookup_error")
    assert row["output_pdf_sha256"] == "out_hash_123"
    assert row.get("pdf_sha256") is None
    assert row.get("credits_charged") is None
    # Verify revision guard handles null credits_charged / pdf_sha256 without treating output_pdf_sha256 as input hash.
    job = main.ProcessJobRequest(job_id="fd_child01", parent_job_id="fd_parent01", customer_id="cust-1", is_clarification_reply=True)
    decision = main.evaluate_revision_guard(job, "out_hash_123", row)
    assert decision["allow"] is True and decision["charge_credit"] is True


# ---------------------------------------------------------------------------
# 3. purge_raw_survey_object — WARNING log on failure (zero PII/secrets)
# ---------------------------------------------------------------------------

def test_purge_raw_survey_object_logs_warning_on_http_and_exception(monkeypatch, caplog):
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "super-secret-token-xyz")

    async def run_http_500():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="resident Jane Doe"))
        ) as client:
            return await main.purge_raw_survey_object(client, "fd_purge500/survey.pdf")

    async def run_timeout():
        def boom(_req):
            raise httpx.ConnectTimeout("timeout with secret")
        async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as client:
            return await main.purge_raw_survey_object(client, "fd_purgeto/survey.pdf")

    with caplog.at_level(logging.WARNING, logger="fdest.engine"):
        assert asyncio.run(run_http_500()) is False
        assert asyncio.run(run_timeout()) is False

    messages = "\n".join(rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING)
    assert "fd_purge500" in messages and "http_500" in messages
    assert "fd_purgeto" in messages and "ConnectTimeout" in messages
    assert "super-secret-token-xyz" not in messages
    assert "Jane Doe" not in messages

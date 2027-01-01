"""Targeted regression tests for FDEST v2.3 Commit 3 (ops, RAM, GDPR purge, revision guard, Railway readiness)."""
from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

import main
from app.engine.replay_guard import sign_request, verify_request
from app.ops.intelligence import LEGACY_JOB_SELECT


def _tiny_pdf(pages: int = 2) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(50, 750, f"Page {i + 1} Door ID: FD-0{i + 1} Status: Fail")
        c.showPage()
    c.save()
    return buf.getvalue()


def test_healthz_reports_bundled_font_temp_dir_and_draft_only_mode():
    client = TestClient(main.app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ready"] is True
    assert data["font_ok"] is True
    assert data["font_source"] == "bundled"
    assert data["temp_dir_writable"] is True
    assert data["draft_only_mode"] is True
    assert data["zero_retention_purge"] is True
    assert data["deepseek_enabled"] is False


def test_inspect_pdf_once_returns_single_reader_and_counts():
    pdf_bytes = _tiny_pdf(2)
    reader, total, scanned = main.inspect_pdf_once(pdf_bytes)
    assert total == 2
    assert scanned == 0
    total2, chunks = main.split_pdf_reader_into_chunks(reader, pdf_bytes, pages_per_chunk=20, overlap=1)
    assert total2 == 2
    assert len(chunks) == 1


def test_purge_raw_survey_object_issues_delete_request(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        return httpx.Response(204)

    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-secret")
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.purge_raw_survey_object(client, "fd_purge01/survey.pdf")

    assert asyncio.run(run()) is True
    assert seen["method"] == "DELETE"
    assert seen["path"].endswith("/storage/v1/object/raw-surveys/fd_purge01/survey.pdf")


def test_revision_guard_prevents_double_charge_and_skips_identical_replay():
    new_job = SimpleNamespace(parent_job_id=None, is_clarification_reply=False, is_trial=False, customer_id="c1")
    assert main.evaluate_revision_guard(new_job, "sha1", None) == {
        "allow": True, "charge_credit": True, "reason": "new_job",
    }

    replay_job = SimpleNamespace(parent_job_id="fd_parent1", is_clarification_reply=False, is_trial=False, customer_id="c1")
    ready_parent = {"customer_id": "c1", "release_state": "READY", "delivery_status": "delivered", "pdf_sha256": "sha1"}
    assert main.evaluate_revision_guard(replay_job, "sha1", ready_parent)["allow"] is False

    clarify_job = SimpleNamespace(parent_job_id="fd_parent1", is_clarification_reply=True, is_trial=False, customer_id="c1")
    hold_parent = {"customer_id": "c1", "release_state": "QUOTE_BLOCKED", "delivery_status": "held", "pdf_sha256": "sha1", "credits_charged": 0}
    rev_unbilled = main.evaluate_revision_guard(clarify_job, "sha1", hold_parent)
    assert rev_unbilled["allow"] is True
    assert rev_unbilled["charge_credit"] is True
    assert rev_unbilled["reason"] == "clarification_resolving_unbilled_hold"

    billed_parent = {"customer_id": "c1", "release_state": "READY", "delivery_status": "delivered", "pdf_sha256": "sha1", "credits_charged": 1}
    rev_billed = main.evaluate_revision_guard(clarify_job, "sha2", billed_parent)
    assert rev_billed["allow"] is True
    assert rev_billed["charge_credit"] is False
    assert rev_billed["reason"] == "clarification_revision_no_double_charge"

    mismatch = main.evaluate_revision_guard(clarify_job, "sha1", {"customer_id": "c2", "release_state": "HOLD"})
    assert mismatch["allow"] is False
    assert mismatch["reason"] == "parent_tenant_mismatch"


def test_hmac_replay_strict_defaults_true_on_railway_production(monkeypatch):
    monkeypatch.delenv("HMAC_REPLAY_STRICT", raising=False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    res = verify_request(raw_body=b"{}", timestamp=None, signature=None, secret="B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx", legacy_secret="B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx")
    assert not res.authenticated
    assert res.reason == "timestamp_required"
    ts = "1700000000"
    sig = sign_request(b"{}", ts, "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx")
    ok = verify_request(raw_body=b"{}", timestamp=ts, signature=sig, secret="B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx", now=1700000010)
    assert ok.authenticated


def test_legacy_job_select_excludes_missing_columns():
    for col in ("delivery_mode", "attempt_count", "delivery_started_at", "delivered_at"):
        assert col not in LEGACY_JOB_SELECT.split(",")


def test_redact_sensitive_scrubs_uk_pii_tokens():
    out = main.redact_sensitive("Bearer tok12345 user@example.co.uk 07700 900123 NI AB123456C")
    assert "tok12345" not in out
    assert "user@example.co.uk" not in out
    assert "07700 900123" not in out
    assert "AB123456C" not in out

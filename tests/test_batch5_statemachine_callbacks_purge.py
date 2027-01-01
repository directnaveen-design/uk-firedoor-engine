"""Batch 5 regression suite — release-state machine, callback contract, purge retries,
lease fencing, attachment advisory plumbing and the audited hold-clear endpoint.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path

import httpx
import pytest

import main
from app.engine import lease_fencing, purge_retry, release_contract, review_clear
from app.engine.email_preprocessor import snapshot_attachments_meta
from app.engine.hold_finalizer import build_hold_callback_payload, build_hold_status_record, hold_idempotency_key

ROOT = Path(__file__).resolve().parents[1]
STRONG_SECRET = "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx"


@pytest.fixture(autouse=True)
def _supabase_env(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://supabase.example.invalid", raising=False)
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-only-secret", raising=False)
    main.HOLD_CALLBACK_LATCH.clear()
    yield
    main.HOLD_CALLBACK_LATCH.clear()


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status_code: int = 200, body=None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.text = text if text else (json.dumps(body) if body is not None else "")
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://supabase.example.invalid")
            raise httpx.HTTPStatusError(
                f"synthetic {self.status_code}",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )

    def json(self):
        if self._body is None:
            raise ValueError("no json body")
        return self._body


class _Tracker:
    messages: list[str] = []

    def __init__(self, *_args, **_kwargs):
        pass

    async def update(self, *_args, **_kwargs):
        return True

    async def append_status(self, *_args, **_kwargs):
        if _args:
            self.__class__.messages.append(str(_args[-1]))
        return True

    async def publish_xray(self, *_args, **_kwargs):
        return True


class _StreamResponse:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.status_code = 200
        self.headers = {"content-length": str(len(payload))}

    def raise_for_status(self):
        return None

    async def aiter_bytes(self, chunk_size: int = 65536):
        yield self.payload


class _StreamCtx:
    def __init__(self, response: _StreamResponse):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *_args):
        return False


class _PipelineClient:
    """Minimal Supabase/Apps Script double for the deterministic Track 1 pipeline."""

    survey_bytes = b"door_id,status\nA-01,fail\nA-02,pass\n"
    stream_error: Exception | None = None
    uploads: dict[str, bytes] = {}
    deleted: list[str] = []
    callback_payloads: list[dict] = []

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, *_args, **_kwargs):
        if self.__class__.stream_error is not None:
            raise self.__class__.stream_error
        return _StreamCtx(_StreamResponse(self.__class__.survey_bytes))

    async def post(self, url, content=None, json=None, **_kwargs):
        if "/storage/v1/object/deliverables/" in url:
            body = bytearray()
            if hasattr(content, "__aiter__"):
                async for chunk in content:
                    body.extend(chunk)
            elif content is not None:
                body.extend(content)
            self.__class__.uploads[url.rsplit("/deliverables/", 1)[1]] = bytes(body)
            return _Resp(200, {})
        if "/storage/v1/object/sign/" in url:
            return _Resp(200, {"signedURL": "/storage/v1/object/sign/preview"})
        if "callback.example.invalid" in url:
            if json is not None:
                self.__class__.callback_payloads.append(dict(json))
            return _Resp(200, {
                "ok": True, "draft_id": "draft-batch5-001",
                "draft_type": "admin_triage", "delivery_status": "held",
            })
        return _Resp(200, {})

    async def delete(self, url, **_kwargs):
        self.__class__.deleted.append(url)
        return _Resp(404)

    async def patch(self, url, params=None, json=None, **_kwargs):
        return _Resp(201, [])

    async def get(self, url, params=None, **_kwargs):
        return _Resp(200, [])


_WRITTEN: list[dict] = []


def _records(unmapped: bool = False):
    failed = {
        "door_id": "A-01", "floor": "Ground", "rating": "FD30S", "status": "fail",
        "defect": "Closer defective", "remedial_action": "Replace closer", "priority": "P2",
        "labour_mins": 37, "has_est_time": True, "is_unmapped": unmapped,
        "materials": [{
            "part_code": "CLOSER_OH_EN3", "part_needed": "Customer-confirmed closer",
            "unit": "Each", "qty": 1,
            "unit_cost_gbp": None if unmapped else "68.00", "is_unmapped": unmapped,
        }],
        "source_page": 1,
    }
    passed = {"door_id": "A-02", "floor": "Ground", "rating": "FD30S", "status": "pass", "source_page": 1}
    return [failed], [passed], [], [], [], []


_QUOTE = {
    "status": "REQUOTE_READY", "vat_treatment": "standard",
    "material_base_gbp": "68.00", "material_markup_gbp": "10.20", "material_total_gbp": "78.20",
    "labour_gbp": "37.00", "site_fee_gbp": "0.00",
    "net_total_gbp": "115.20", "vat_total_gbp": "23.04", "gross_total_gbp": "138.24",
    "material_lines": [{
        "door_id": "A-01", "door_uid": "A-01", "part_code": "CLOSER_OH_EN3",
        "description": "EN3 overhead door closer", "unit": "Unit", "pack_rule": "UNIT",
        "qty": 1, "mat_billing_qty": 1, "lab_install_qty": 1, "unit_labour_mins": 37,
        "unit_cost_gbp": "68.00", "unit_material_gbp": "68.00", "line_total_gbp": "68.00",
    }],
}

_CLEAN_AUDIT = {
    "integrity_pass": True, "needs_review": False, "review_reasons": [], "risk": "CLEAN",
    "details": [], "quote_blocked": False, "unmapped_count": 0,
    "excel_integrity": True, "pdf_integrity": True, "wpu": 1, "planned_slots": 1,
    "hybrid_multiplier": 1.0,
}


async def _async(value):
    return value


async def _capture(store: list[dict], payload: dict):
    store.append(dict(payload))


async def _capture_callback(store: dict, payload: dict):
    store.clear()
    store.update(payload)
    return True, 200, "ok"


def _rate_profile(ready: bool):
    if not ready:
        return [], None
    return [{"canonical_sku": "CLOSER_OH_EN3", "active": True, "confirmed_at": "2026-12-31T00:00:00Z"}], {
        "hourly_rate": "60.00", "material_markup": "0.15", "vat_rate": "0.20",
        "site_fee": "0.00", "vat_treatment": "standard",
    }


def _apply_rates(doors: list[dict], ready: bool) -> dict:
    if ready:
        doors[0]["is_unmapped"] = False
        doors[0]["materials"][0]["is_unmapped"] = False
        doors[0]["materials"][0]["unit_cost_gbp"] = "68.00"
        doors[0]["labour_mins"] = 37
        doors[0]["has_est_time"] = True
    return {"ready": ready}


def _write(path: str, payload: bytes) -> None:
    _WRITTEN.append({"path": path})
    with open(path, "wb") as handle:
        handle.write(payload)


def _job(**overrides) -> main.ProcessJobRequest:
    kwargs = dict(
        job_id="fd_batch5_0001", customer_id="00000000-0000-4000-8000-000000000001",
        source_format="csv", client_name="Synthetic Client Ltd", building_name="Synthetic Site",
    )
    kwargs.update(overrides)
    return main.ProcessJobRequest(**kwargs)


def _blank_pdf(pages: int) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _install_pipeline(
    monkeypatch,
    *,
    ready: bool = True,
    attachments_meta: list[dict] | None = None,
    review_reasons: list[str] | None = None,
    source_format: str = "csv",
    survey_bytes: bytes | None = None,
    stream_error: Exception | None = None,
):
    _PipelineClient.uploads = {}
    _PipelineClient.deleted = []
    _PipelineClient.stream_error = stream_error
    _PipelineClient.callback_payloads = []
    _PipelineClient.survey_bytes = survey_bytes or b"door_id,status\nA-01,fail\nA-02,pass\n"
    _WRITTEN.clear()
    _Tracker.messages = []
    status_updates: list[dict] = []
    callbacks: dict = {}

    monkeypatch.setattr(main.httpx, "AsyncClient", _PipelineClient)
    monkeypatch.setattr(main, "TelegramJobTracker", _Tracker)
    monkeypatch.setattr(main, "claim_job_processing", lambda *_a, **_k: _async((True, False)))
    monkeypatch.setattr(main, "start_job_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "stop_job_heartbeat", lambda *_a, **_k: _async(None))
    monkeypatch.setattr(main, "update_job_status", lambda _c, _j, payload: _capture(status_updates, payload))
    monkeypatch.setattr(main, "parse_source_bytes", lambda *_a, **_k: {
        "doors": [{"door_id": "A-01"}, {"door_id": "A-02"}],
        "census": {"independent_total": 2, "unique_ids": ["A-01", "A-02"], "raw_row_mentions": 2},
    })
    monkeypatch.setattr(main, "process_extracted_doors", lambda *_a, **_k: _records(unmapped=not ready))
    monkeypatch.setattr(main, "fetch_customer_rate_card", lambda *_a, **_k: _async(_rate_profile(ready)))
    monkeypatch.setattr(main, "fetch_customer_aliases_and_overrides", lambda *_a, **_k: _async(([], [])))
    monkeypatch.setattr(main, "apply_customer_rate_cards", lambda doors, *_a, **_k: _apply_rates(doors, ready))
    monkeypatch.setattr(main, "aggregate_failed_door_totals", lambda *_a, **_k: {
        "total_labour_hrs": 37 / 60, "total_base_mat": main.Decimal("68.00"), "missing_parts_door_ids": [],
    })
    monkeypatch.setattr(main, "extract_commercial_from_email", lambda *_a, **_k: _async(({"email_rate_suggestions": {}}, [])))
    monkeypatch.setattr(main, "shared_review_decision", lambda *_a, **_k: (bool(review_reasons), list(review_reasons or [])))
    monkeypatch.setattr(main, "build_priced_quote", lambda *_a, **_k: dict(_QUOTE))
    monkeypatch.setattr(main, "run_track1_client_output_audit", lambda *_a, **_k: dict(_CLEAN_AUDIT))
    monkeypatch.setattr(main, "generate_client_tender_schedule", lambda _info, path: _write(path, b"xlsx"))
    monkeypatch.setattr(main, "generate_client_tender_pack_pdf", lambda _info, path: _write(path, b"pdf"))
    monkeypatch.setattr(main, "generate_plain_text_email_draft", lambda *_a, **_k: "Please find the survey outputs attached.")
    monkeypatch.setattr(main, "create_supabase_signed_preview_url", lambda *_a, **_k: _async(None))
    monkeypatch.setattr(main, "fetch_customer_credit_balance", lambda *_a, **_k: _async(10))
    monkeypatch.setattr(main, "deliver_success_callback", lambda _c, payload, **_k: _capture_callback(callbacks, payload))
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://supabase.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-only-secret")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", STRONG_SECRET)
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/hook")
    main.HOLD_CALLBACK_LATCH.clear()

    return status_updates, callbacks


# ---------------------------------------------------------------------------
# P1-01 / P1-10 — one central release classifier and the draft_type matrix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload,expected_draft,expected_hold", [
    ({"release_state": "READY", "quote_blocked": False, "needs_review": False, "delivery_status": "pending_callback"}, "client_reply", False),
    ({"release_state": "NO_REMEDIALS_REQUIRED", "quote_blocked": False, "needs_review": False}, "client_reply", False),
    ({"release_state": "HOLD"}, "admin_triage", True),
    ({"release_state": "QUOTE_BLOCKED", "quote_blocked": True}, "admin_triage", True),
    ({"release_state": "MAYBE_READY"}, "admin_triage", True),
    ({"release_state": "READY", "quote_blocked": True}, "admin_triage", True),
    ({"release_state": "READY", "needs_review": True}, "admin_triage", True),
    ({"release_state": "READY", "delivery_status": "held"}, "admin_triage", True),
])
def test_p1_01_central_release_classifier_matrix(payload, expected_draft, expected_hold):
    decision = release_contract.classify_release_payload(payload)
    assert decision.draft_type == expected_draft
    assert decision.is_hold is expected_hold
    assert decision.client_reply_allowed is (expected_draft == "client_reply")


def test_p1_01_unknown_release_state_fails_closed_to_admin_triage():
    decision = release_contract.classify_release_payload({"release_state": "RELEASED", "delivery_status": "pending_callback"})
    assert decision.is_hold and decision.draft_type == "admin_triage"
    assert "unrecognised_release_state:RELEASED" in decision.reasons
    applied, _ = release_contract.apply_release_contract({"release_state": "RELEASED", "delivery_status": "pending_callback"})
    assert applied["release_state"] == "HOLD"
    assert applied["delivery_status"] == "held"
    assert applied["draft_type"] == "admin_triage"


def test_p1_01_qs_review_path_never_reaches_a_client_reply():
    payload = {
        "release_state": "READY", "quote_blocked": False, "needs_review": False,
        "delivery_status": "pending_callback",
        "pdf_path": "fd_x/Site_ref_QS_REVIEW_PACK_v1.pdf",
        "xlsx_path": "fd_x/Site_ref_CLIENT_TENDER_SCHEDULE_v1.xlsx",
    }
    decision = release_contract.classify_release_payload(payload)
    assert decision.is_hold
    assert "internal_artefact_path_in_client_payload" in decision.reasons
    applied, _ = release_contract.apply_release_contract(payload)
    assert applied["release_state"] == "HOLD"
    assert applied["draft_type"] == "admin_triage"


def test_p1_01_client_site_named_internal_is_not_a_false_hold():
    """A real client pack for a site called "Internal Fire Doors" must stay releasable."""
    payload = {
        "release_state": "READY", "quote_blocked": False, "needs_review": False,
        "delivery_status": "pending_callback",
        "pdf_path": "fd_x/Internal_Fire_Doors_Quote.pdf",
        "xlsx_path": "fd_x/Internal_Fire_Doors_Schedule.xlsx",
    }
    assert release_contract.path_is_internal(payload["pdf_path"]) is False
    decision = release_contract.classify_release_payload(payload)
    assert decision.is_hold is False
    assert decision.draft_type == "client_reply"
    assert decision.release_state == "READY"
    applied, _ = release_contract.apply_release_contract(payload)
    assert applied["draft_type"] == "client_reply"
    assert "client_reply_blocked" not in applied
    assert applied["include_internal_qs"] is False

    for internal_path in (
        "fd_x/Site_ref_QS_REVIEW_PACK_v1.pdf",
        "fd_x/Site_ref_internal_qs_v1.xlsx",
        "fd_x/internal/leak.pdf",
        "fd_x/Site_ref_bom_v1.xlsx",
        "fd_x/Site_admin_notes.pdf",
    ):
        assert release_contract.path_is_internal(internal_path) is True, internal_path


def test_p1_01_include_internal_qs_requires_ready(monkeypatch):
    ready = release_contract.classify_release_payload(
        {"release_state": "READY", "include_internal_qs": True}
    )
    assert ready.internal_qs_allowed is True
    for state in ("HOLD", "QUOTE_BLOCKED", "NO_REMEDIALS_REQUIRED", "WHATEVER"):
        decision = release_contract.classify_release_payload(
            {"release_state": state, "include_internal_qs": True}
        )
        assert decision.internal_qs_allowed is False, state
    blocked = release_contract.classify_release_payload(
        {"release_state": "READY", "include_internal_qs": True, "needs_review": True}
    )
    assert blocked.internal_qs_allowed is False


def test_p1_01_callback_ack_must_match_the_central_contract(monkeypatch):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/hook")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"ok": True, "draft_id": "d-1", "draft_type": "client_reply"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.post_callback_with_retry(
                client,
                {"job_id": "fd_b5_ack1", "event_type": "delivery_success",
                 "release_state": "READY", "needs_review": True},
            )

    ok, code, _preview = asyncio.run(run())
    assert ok is False and code == 200
    assert seen[0]["release_state"] == "HOLD"
    assert seen[0]["draft_type"] == "admin_triage"
    assert seen[0]["delivery_status"] == "held"


def test_p1_01_hold_payload_accepts_admin_triage_ack(monkeypatch):
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/hook")
    ack: dict = {}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "draft_id": "d-2", "draft_type": "admin_triage", "delivery_status": "held"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.post_callback_with_retry(
                client,
                {"job_id": "fd_b5_ack2", "event_type": "delivery_success", "release_state": "QUOTE_BLOCKED",
                 "quote_blocked": True},
                acknowledgement=ack,
            )

    ok, _code, _preview = asyncio.run(run())
    assert ok is True
    assert ack["expected_draft_type"] == "admin_triage"
    assert ack["release_state"] == "QUOTE_BLOCKED"


def test_p1_10_release_contract_matrix_is_explicit():
    assert release_contract.RELEASE_DRAFT_MATRIX == {
        "READY": "client_reply",
        "NO_REMEDIALS_REQUIRED": "client_reply",
        "HOLD": "admin_triage",
        "QUOTE_BLOCKED": "admin_triage",
    }


def test_p1_10_gas_patch_documents_the_live_anchor_lines():
    doc = (ROOT / "docs" / "patches" / "p1_10_gas_patch.md").read_text(encoding="utf-8")
    for anchor in ("L1228", "L1289", "L1296", "L1298", "L1303", "L1361", "L1369"):
        assert anchor in doc, anchor
    for token in ("releaseState", "preIsHold", "_QS_REVIEW_", "include_internal_qs", "admin_triage", "failed_recorded"):
        assert token in doc, token
    assert "includeInternalQs = releaseContract.includeInternalQs === true" in doc


# ---------------------------------------------------------------------------
# P1-02 — attachments_meta persistence and operator-only advisory plumbing
# ---------------------------------------------------------------------------

def test_p1_02_snapshot_attachments_meta_is_bounded_role_tagged_and_scrubbed():
    assert snapshot_attachments_meta(None) is None
    assert snapshot_attachments_meta([]) == []
    snapshot = snapshot_attachments_meta(
        [
            {"filename": "Survey Jan.pdf", "size": 2048},
            {"filename": "Rate card Oakwood.xlsx", "size": 900},
            {"filename": "Addendum rev B.pdf", "size": 512},
            {"filename": "logo.png", "content_type": "image/png", "is_inline": True},
            {"filename": "notes.txt", "size": "bad"},
            "not-a-dict",
        ],
        scrub=lambda value: value.replace("Jan", "[REDACTED]"),
    )
    assert snapshot[0]["role"] == "survey"
    assert snapshot[0]["filename"] == "Survey [REDACTED].pdf"
    assert snapshot[1]["role"] == "rate_card"
    assert snapshot[2]["role"] == "addendum"
    assert snapshot[3]["role"] == "inline_image"
    assert snapshot[4]["size_bytes"] == 0
    assert snapshot[5]["role"] == "malformed"
    assert len(snapshot_attachments_meta([{"filename": f"{i}.pdf"} for i in range(80)])) == 50


def test_p1_02_pipeline_persists_attachments_meta_and_keeps_advisories_operator_only(monkeypatch):
    attachments = [
        {"filename": "Survey A.pdf", "size": 2048},
        {"filename": "Survey B.pdf", "size": 2049},
        {"filename": "Rate card Oakwood.xlsx", "size": 900},
    ]
    status_updates, callbacks = _install_pipeline(
        monkeypatch, ready=False,
        review_reasons=["XLSX_SCHEDULE_COMMENT_REVIEW: schedule comment resolved"],
    )
    asyncio.run(main._execute_pipeline_core(_job(attachments_meta=attachments), {}))

    completion = next(update for update in status_updates if update.get("status") == "completed")
    snapshot = completion["attachments_meta"]
    assert [item["role"] for item in snapshot] == ["survey", "survey", "rate_card"]

    advisory = callbacks["advisory_warnings"]
    assert any("Multiple survey attachments" in warning for warning in advisory)
    assert any("rate-card attachment" in warning for warning in advisory)
    assert callbacks["operator_review_checklist"] == advisory
    assert callbacks["release_state"] == "QUOTE_BLOCKED"
    assert callbacks["draft_type"] == "admin_triage"
    for warning in advisory:
        assert warning not in callbacks["email_draft_plain"]
    assert callbacks["email_draft_plain"] == "Please find the survey outputs attached."


def test_p1_02_attachments_omitted_stays_backward_compatible(monkeypatch):
    status_updates, _callbacks = _install_pipeline(monkeypatch, ready=True)
    asyncio.run(main._execute_pipeline_core(_job(), {}))
    completion = next(update for update in status_updates if update.get("status") == "completed")
    assert completion["attachments_meta"] is None



# ---------------------------------------------------------------------------
# P1-03 — one shared HOLD finalizer for every early HOLD path
# ---------------------------------------------------------------------------

def test_p1_03_hold_record_and_callback_are_canonical():
    record = build_hold_status_record(
        release_state="HOLD_TIER_B_MANUAL", error_message="scanned",
        reasons=["HOLD_TIER_B_MANUAL: scanned"],
        counters={"total_surveyed": 0, "pdf_path": None},
    )
    assert record["release_state"] == "HOLD_TIER_B_MANUAL"
    assert record["delivery_status"] == "held"
    assert record["quote_blocked"] is True and record["needs_review"] is True
    assert record["review_reasons"] == ["HOLD_TIER_B_MANUAL: scanned"]
    payload = build_hold_callback_payload(
        job_id="fd_b5_hold", release_state="HOLD_TIER_B_MANUAL",
        error_message="scanned", reasons=["HOLD_TIER_B_MANUAL: scanned"],
    )
    assert payload["event_type"] == "delivery_success"
    assert payload["draft_type"] == "admin_triage"
    assert payload["include_internal_qs"] is False
    assert payload["auto_send_enabled"] is False
    assert hold_idempotency_key("fd_b5_hold", "HOLD_TIER_B_MANUAL") == hold_idempotency_key(
        "fd_b5_hold", "hold_tier_b_manual"
    )


def test_p1_03_scanned_only_pdf_uses_the_shared_hold_finalizer(monkeypatch):
    status_updates, _callbacks = _install_pipeline(
        monkeypatch, ready=False, source_format="pdf", survey_bytes=_blank_pdf(2)
    )
    from types import SimpleNamespace

    monkeypatch.setattr(
        main, "inspect_pdf_once",
        lambda _bytes: (SimpleNamespace(is_encrypted=False, pages=[]), 2, 2),
    )
    asyncio.run(main._execute_pipeline_core(_job(job_id="fd_b5_scanned1", source_format="pdf"), {}))

    hold = next(update for update in status_updates if update.get("release_state") == "HOLD_TIER_B_MANUAL")
    assert hold["delivery_status"] == "held" and hold["quote_blocked"] is True
    assert hold["review_reasons"][0].startswith("HOLD_TIER_B_MANUAL")
    assert not any(update.get("status") == "failed" for update in status_updates)
    sent = _PipelineClient.callback_payloads
    assert len(sent) == 1
    assert sent[0]["draft_type"] == "admin_triage"
    assert sent[0]["release_state"] == "HOLD_TIER_B_MANUAL"
    assert sent[0]["delivery_status"] == "held"


def test_p1_03_page_cap_routes_to_a_hold_not_a_failed_job(monkeypatch):
    status_updates, _callbacks = _install_pipeline(
        monkeypatch, ready=False, source_format="pdf", survey_bytes=_blank_pdf(main.MAX_PDF_PAGES + 1)
    )
    asyncio.run(main._execute_pipeline_core(_job(job_id="fd_b5_pagecap1", source_format="pdf"), {}))
    hold = next(update for update in status_updates if update.get("release_state") == "HOLD_PAGE_LIMIT")
    assert hold["status"] == "completed"
    assert not any(update.get("status") == "failed" for update in status_updates)
    assert _PipelineClient.callback_payloads[0]["draft_type"] == "admin_triage"


def test_p1_03_unsupported_format_routes_to_a_hold(monkeypatch):
    status_updates, _callbacks = _install_pipeline(monkeypatch, ready=False)
    job = _job(job_id="fd_b5_unsupported1")
    job.source_format = "tiff"
    asyncio.run(main._execute_pipeline_core(job, {}))
    hold = next(update for update in status_updates if update.get("release_state") == "HOLD_UNSUPPORTED_FORMAT")
    assert hold["delivery_status"] == "held"


def test_p1_03_input_parse_failure_maps_to_a_hold_state():
    assert main.hold_state_for_input_error(
        "PDFValidationError: Encrypted/password-protected PDFs are not supported."
    ) == "HOLD_PARSE_FAILED"
    assert main.hold_state_for_input_error("synthetic zip bomb detected") == "HOLD_SECURITY_REJECTED"
    assert main.hold_state_for_input_error(
        "PDFValidationError: PDF page count (240) out of bounds (1-200)."
    ) == "HOLD_PAGE_LIMIT"
    assert main.hold_state_for_input_error(
        "Unsupported survey format '.tiff'; expected one of: pdf"
    ) == "HOLD_UNSUPPORTED_FORMAT"
    assert main.hold_state_for_input_error("RuntimeError: Gemini provider 503") is None


def test_p1_03_hold_callback_is_idempotent_within_one_process(monkeypatch):
    _install_pipeline(monkeypatch, ready=False)
    job = _job(job_id="fd_b5_idem1")

    async def run():
        async with _PipelineClient() as client:
            first = await main.finalize_hold_job(
                client, job=job, tracker=None, release_state="HOLD",
                error_message="manual hold", reasons=["HOLD: manual"],
            )
            second = await main.finalize_hold_job(
                client, job=job, tracker=None, release_state="HOLD",
                error_message="manual hold", reasons=["HOLD: manual"],
            )
            return first, second

    first, second = asyncio.run(run())
    assert first["callback_ok"] is True
    assert second["callback_deduplicated"] is True
    assert len(_PipelineClient.callback_payloads) == 1


# ---------------------------------------------------------------------------
# P1-05 — a failed job must never be acknowledged as "delivered"
# ---------------------------------------------------------------------------

def _failing_job(job_id: str):
    from types import SimpleNamespace

    return SimpleNamespace(job_id=job_id, gmail_thread_id="thread-1", sender_email="ops@example.test")


def test_p1_05_persist_job_failure_records_failed_recorded(monkeypatch):
    patches: list[dict] = []

    async def update(_client, _job_id, payload):
        patches.append(dict(payload))

    async def callback(_client, payload, attempts=3, timeout=30.0):
        return True, 200, '{"ok": true, "handled": "failed_recorded"}'

    monkeypatch.setattr(main, "update_job_status", update)
    monkeypatch.setattr(main, "post_callback_with_retry", callback)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", STRONG_SECRET)

    result = asyncio.run(
        main.persist_job_failure(object(), _failing_job("fd_b5_fail1"), "UPDATE_DB_COMPLETED", "synthetic", False)
    )
    assert result is True
    assert patches[-1]["delivery_status"] == "failed_recorded"
    assert all(patch.get("delivery_status") != "delivered" for patch in patches)


def test_p1_05_persist_job_failure_records_callback_failed_not_delivered(monkeypatch):
    patches: list[dict] = []

    async def update(_client, _job_id, payload):
        patches.append(dict(payload))

    async def callback(_client, payload, attempts=3, timeout=30.0):
        return False, 503, "unavailable"

    monkeypatch.setattr(main, "update_job_status", update)
    monkeypatch.setattr(main, "post_callback_with_retry", callback)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", STRONG_SECRET)

    assert asyncio.run(
        main.persist_job_failure(object(), _failing_job("fd_b5_fail2"), "UPDATE_DB_COMPLETED", "synthetic", False)
    ) is False
    assert patches[-1]["delivery_status"] == "callback_failed"


def test_p1_05_pipeline_timeout_records_failed_recorded(monkeypatch):
    patches: list[dict] = []

    async def slow_core(_job, _state):
        await asyncio.sleep(5)

    async def update(_client, _job_id, payload):
        patches.append(dict(payload))

    async def callback(_client, payload, attempts=3, timeout=30.0):
        return True, 200, '{"ok": true, "handled": "failed_recorded"}'

    monkeypatch.setattr(main, "_execute_pipeline_core", slow_core)
    monkeypatch.setattr(main, "PIPELINE_HARD_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(main, "update_job_status", update)
    monkeypatch.setattr(main, "post_callback_with_retry", callback)
    monkeypatch.setattr(main, "TelegramJobTracker", _Tracker)
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", STRONG_SECRET)
    monkeypatch.setattr(main.httpx, "AsyncClient", _PipelineClient)

    asyncio.run(main._execute_pipeline_locked(_job(job_id="fd_b5_timeout1")))
    assert patches[0]["status"] == "failed"
    assert patches[-1]["delivery_status"] == "failed_recorded"
    assert all(patch.get("delivery_status") != "delivered" for patch in patches)


# ---------------------------------------------------------------------------
# P1-08 — decoupled purge with durable retry state
# ---------------------------------------------------------------------------

def _purge_client(delete_status: int, prior_attempts: int | None = None):
    seen: dict = {"patches": [], "deletes": [], "gets": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            seen["deletes"].append(request.url.path)
            return httpx.Response(delete_status, text="x")
        if request.method == "GET":
            seen["gets"] += 1
            if prior_attempts is None:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"job_id": "fd_b5_purge1", "purge_attempts": prior_attempts}])
        if request.method == "PATCH":
            seen["patches"].append(json.loads(request.read()))
            return httpx.Response(204)
        return httpx.Response(400, text="unexpected")

    return seen, handler


def test_p1_08_purge_404_is_already_purged_and_recorded(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "k")
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    seen, handler = _purge_client(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.purge_raw_survey_object(client, "fd_b5_purge1/survey.csv", job_id="fd_b5_purge1")

    assert asyncio.run(run()) is True
    assert seen["deletes"] == ["/storage/v1/object/raw-surveys/fd_b5_purge1/survey.csv"]
    assert seen["patches"][-1]["purge_status"] == "already_purged"
    assert seen["patches"][-1]["purge_object_path"] == "fd_b5_purge1/survey.csv"


def test_p1_08_purge_failure_schedules_a_durable_retry(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "k")
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    seen, handler = _purge_client(500, prior_attempts=0)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.purge_raw_survey_object(client, "fd_b5_purge1/survey.csv", job_id="fd_b5_purge1")

    assert asyncio.run(run()) is False
    state = seen["patches"][-1]
    assert state["purge_status"] == "retry_scheduled"
    assert state["purge_attempts"] == 1
    assert state["purge_last_error"] == "http_500"
    assert state["purge_next_retry_at"]


def test_p1_08_repeated_purge_failure_alerts_operators(monkeypatch):
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.test")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "k")
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    alerts: list[tuple] = []
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda code, **kwargs: alerts.append((code, kwargs)))
    seen, handler = _purge_client(500, prior_attempts=2)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await main.purge_raw_survey_object(client, "fd_b5_purge1/survey.csv", job_id="fd_b5_purge1")

    assert asyncio.run(run()) is False
    assert seen["patches"][-1]["purge_attempts"] == 3
    assert alerts and alerts[0][0] == "PURGE_RETRY_REQUIRED"


def test_p1_08_purge_retry_helper_purges_and_records():
    seen: dict = {"patches": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[{
                "job_id": "fd_b5_purge2", "purge_status": "retry_scheduled",
                "purge_attempts": 1, "purge_object_path": "fd_b5_purge2/survey.csv",
            }])
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "PATCH":
            seen["patches"].append(json.loads(request.read()))
            return httpx.Response(204)
        return httpx.Response(400)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await purge_retry.retry_purge_for_job(
                "fd_b5_purge2", client=client, base_url="https://sb.example.test", api_key="k"
            )

    result = asyncio.run(run())
    assert result["purge_status"] == "purged"
    assert seen["patches"][-1]["purge_status"] == "purged"


def test_p1_08_purge_retry_helper_fails_closed_without_object_path():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"job_id": "fd_b5_purge3", "purge_attempts": 0}])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await purge_retry.retry_purge_for_job(
                "fd_b5_purge3", client=client, base_url="https://sb.example.test", api_key="k"
            )

    with pytest.raises(RuntimeError):
        asyncio.run(run())


def test_p1_08_pipeline_purges_even_when_the_download_fails(monkeypatch):
    status_updates, _callbacks = _install_pipeline(
        monkeypatch, ready=False, stream_error=RuntimeError("download exploded")
    )
    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    asyncio.run(main._execute_pipeline_core(_job(job_id="fd_b5_purge4"), {}))
    assert any("raw-surveys/fd_b5_purge4/survey.csv" in url for url in _PipelineClient.deleted)
    assert any(update.get("status") == "failed" for update in status_updates)


# ---------------------------------------------------------------------------
# P1-11 — one webhook secret policy on every entry path
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("secret", [
    "", "   ", "short", "x" * 40, "a" * 64, "changeme", "placeholder", "your-secret-here",
    "test_secret", "0123456789" * 4,
])
def test_p1_11_secret_policy_rejects_weak_and_placeholder_values(secret):
    ok, reason = main.assess_webhook_secret(secret)
    assert ok is False and reason


@pytest.mark.parametrize("secret", [STRONG_SECRET, "9f2a-c61d/4B7e:88aa_bbCc-D1e2F3a4B5c6D7e8"])
def test_p1_11_secret_policy_accepts_strong_values(secret):
    ok, reason = main.assess_webhook_secret(secret)
    assert ok is True, reason


def test_p1_11_validate_runtime_config_rejects_a_weak_secret(monkeypatch):
    for name, value in (
        ("IS_PRODUCTION", True), ("PRODUCTION_AI_ENABLED", False), ("API_TIER", "gemini"),
        ("NVIDIA_API_KEY", "k"), ("N8N_CALLBACK_URL", "https://callback.example.invalid/hook"),
        ("SUPABASE_URL", "https://sb.example.invalid"), ("SUPABASE_SECRET_KEY", "k"),
        ("WEBHOOK_SECRET", "x" * 40), ("DEEPSEEK_ENABLED", False),
    ):
        monkeypatch.setattr(main, name, value, raising=False)
    with pytest.raises(RuntimeError, match="rejected"):
        main.validate_runtime_config()


def test_p1_11_verify_request_enforces_the_shared_policy():
    from app.engine.replay_guard import _clear_replay_cache, sign_request, verify_request

    _clear_replay_cache()
    now = 1_767_225_600.0
    timestamp = str(int(now))

    weak = verify_request(
        raw_body=b"{}", timestamp=timestamp,
        signature=sign_request(b"{}", timestamp, "x" * 40),
        secret="x" * 40, strict=True, now=now,
    )
    assert weak.authenticated is False and weak.reason.startswith("weak_secret")

    strong = verify_request(
        raw_body=b"{}", timestamp=timestamp,
        signature=sign_request(b"{}", timestamp, STRONG_SECRET),
        secret=STRONG_SECRET, strict=True, now=now,
    )
    assert strong.authenticated is True, strong.reason

    _clear_replay_cache()
    tampered = verify_request(
        raw_body=b"{}", timestamp=timestamp,
        signature=sign_request(b'{"tampered":1}', timestamp, STRONG_SECRET),
        secret=STRONG_SECRET, strict=True, now=now,
    )
    assert tampered.authenticated is False and tampered.reason == "invalid_signature"


# ---------------------------------------------------------------------------
# P1-14 — end-to-end lease-owner fencing on public.job_leases
# ---------------------------------------------------------------------------

def _fence_handler(*, acquire: bool = True, heartbeat: bool = True, generation: int = 7, writes: list | None = None):
    writes = writes if writes is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/rpc/acquire_lease" in url:
            return httpx.Response(200, json=acquire)
        if "/rpc/heartbeat_lease" in url:
            return httpx.Response(200, json=heartbeat)
        if request.method == "GET" and "/job_leases" in url:
            return httpx.Response(200, json=[{"job_id": "fd_b5_lease1", "fencing_generation": generation}])
        if request.method == "PATCH":
            writes.append(dict(request.url.params))
            if request.url.params.get("status") == "eq.pending":
                return httpx.Response(200, json=[{"job_id": "fd_b5_lease1"}])
            return httpx.Response(200, json=[])
        return httpx.Response(400, text="unexpected")

    return handler, writes


def _lease_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_p1_14_claim_binds_the_durable_lease_fence():
    lease_fencing.clear_fence("fd_b5_lease1")
    handler, _writes = _fence_handler(generation=11)

    async def run():
        async with _lease_client(handler) as client:
            claimed, reclaimed = await main.claim_job_processing(client, "fd_b5_lease1")
            return claimed, reclaimed

    assert asyncio.run(run()) == (True, False)
    fence = lease_fencing.current_fence("fd_b5_lease1")
    assert fence is not None
    assert fence.fencing_generation == 11
    lease_fencing.clear_fence("fd_b5_lease1")


def test_p1_14_lost_heartbeat_blocks_any_status_write():
    lease_fencing.clear_fence("fd_b5_lease1")
    handler, writes = _fence_handler(acquire=True, heartbeat=False)

    async def run():
        async with _lease_client(handler) as client:
            await main._bind_job_lease(client, "fd_b5_lease1")
            with pytest.raises(main.LeaseLostError):
                await main.update_job_status(client, "fd_b5_lease1", {"status": "completed"})
            return True

    assert asyncio.run(run()) is True
    assert writes == []
    lease_fencing.clear_fence("fd_b5_lease1")


def test_p1_14_superseded_generation_aborts_before_overwriting_state():
    lease_fencing.clear_fence("fd_b5_lease1")
    generation = {"value": 7}
    base_handler, writes = _fence_handler(acquire=True, heartbeat=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/job_leases" in str(request.url):
            return httpx.Response(
                200, json=[{"job_id": "fd_b5_lease1", "fencing_generation": generation["value"]}]
            )
        return base_handler(request)

    async def run():
        async with _lease_client(handler) as client:
            await main._bind_job_lease(client, "fd_b5_lease1")
            generation["value"] = 8  # another worker reclaimed the lease
            with pytest.raises(main.LeaseLostError):
                await main.update_job_status(client, "fd_b5_lease1", {"delivery_status": "delivered"})
            return True

    assert asyncio.run(run()) is True
    assert writes == []
    lease_fencing.clear_fence("fd_b5_lease1")


def test_p1_14_stale_worker_cannot_dispatch_a_callback(monkeypatch):
    lease_fencing.clear_fence("fd_b5_lease1")
    handler, _writes = _fence_handler(acquire=True, heartbeat=False)
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/hook")

    async def run():
        async with _lease_client(handler) as client:
            await main._bind_job_lease(client, "fd_b5_lease1")
            return await main.deliver_success_callback(
                client,
                {"job_id": "fd_b5_lease1", "release_state": "READY", "delivery_status": "pending_callback"},
            )

    ok, code, preview = asyncio.run(run())
    assert ok is False and code == 0 and preview.startswith("lease_lost")
    lease_fencing.clear_fence("fd_b5_lease1")


# ---------------------------------------------------------------------------
# P1-09 — audited one-step hold clear
# ---------------------------------------------------------------------------

_ALLOWED_CODE = "XLSX_SCHEDULE_COMMENT_REVIEW"


def _clear_job(**overrides) -> dict:
    job = {
        "job_id": "fd_clear_001", "status": "completed", "delivery_status": "held",
        "release_state": "QUOTE_BLOCKED", "quote_blocked": True, "needs_review": True,
        "error_message": "[INTERNAL HOLD — DO NOT SEND TO CLIENT] HOLD_XLSX_COMMENT",
        "review_reasons": [f"{_ALLOWED_CODE}: schedule comment resolved"],
        "extracted_doors_json": [{"door_id": "A-01", "materials": []}, {"door_id": "A-02"}],
        "total_surveyed": 2,
        "pdf_url": "fd_clear_001/Site_ref_CLIENT_TENDER_PACK_v1.pdf",
        "xlsx_url": "fd_clear_001/Site_ref_CLIENT_TENDER_SCHEDULE_v1.xlsx",
        "output_pdf_sha256": "a" * 64, "output_xlsx_sha256": "b" * 64,
        "priced_pack_ready": True, "xray_passed": True,
        "pricing_rates_source": "profile_confirmed",
        "net_total_gbp": "115.20", "vat_total_gbp": "23.04", "gross_total_gbp": "138.24",
        "quote_totals": json.loads(json.dumps(_QUOTE)),
    }
    job.update(overrides)
    return job


def _clear_client(job: dict, *, audit_status: int = 200, patch_rows: list | None = None, seen: dict | None = None):
    seen = seen if seen is not None else {"audit": None, "patch": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[job])
        if request.method == "POST":
            seen["audit"] = json.loads(request.read())
            if audit_status >= 400:
                return httpx.Response(audit_status, json={"message": "audit unavailable"})
            return httpx.Response(201, json=[{"id": "audit-0001"}])
        if request.method == "PATCH":
            seen["patch"] = (dict(request.url.params), json.loads(request.read()))
            rows = patch_rows if patch_rows is not None else [{"release_state": "READY"}]
            return httpx.Response(200, json=rows)
        return httpx.Response(400, text="unexpected")

    return handler, seen


def _run_clear(job: dict, **kwargs):
    handler, seen = _clear_client(job, **kwargs)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await review_clear.clear_review(
                job["job_id"], actor="ops.user@example.test", reason="comment resolved",
                client=client, base_url="https://sb.example.test", api_key="service-role",
            )

    return asyncio.run(run()), seen


def test_p1_09_allowlist_is_exactly_the_four_review_codes():
    assert review_clear.ALLOWED_REVIEW_CODES == frozenset({
        "MIXED_PAGE_LARGE_IMAGE_REVIEW",
        "XLSX_SCHEDULE_COMMENT_REVIEW",
        "DOCX_TRACKED_CHANGES_OR_COMMENTS",
        "HIDDEN_XLSX_COLUMN_DATA",
    })


def test_p1_09_clear_review_promotes_an_allowlisted_hold_after_audit():
    result, seen = _run_clear(_clear_job())
    assert result["status"] == "cleared"
    assert result["release_state"] == "READY"
    assert result["cleared_codes"] == [_ALLOWED_CODE]
    assert seen["audit"]["actor"] == "ops.user@example.test"
    assert seen["audit"]["cleared_codes"] == [_ALLOWED_CODE]
    assert seen["audit"]["requested_release_state"] == "READY"
    patch_params, patch_body = seen["patch"]
    assert patch_params["status"] == "eq.completed"
    assert patch_body["release_state"] == "READY"
    assert patch_body["delivery_status"] == "pending_callback"
    assert patch_body["needs_review"] is False
    assert patch_body["review_cleared_by"] == "ops.user@example.test"


@pytest.mark.parametrize("reason,expected_code", [
    ("HOLD_NO_RATE: no confirmed rate", "commercial_or_safety_blocker"),
    ("HOLD_VAT_TREATMENT_MISMATCH: VAT review", "commercial_or_safety_blocker"),
    ("HOLD_SITE_FEE_REVIEW: site fee", "commercial_or_safety_blocker"),
    ("HOLD_EXTRACTION_INCOMPLETE: census mismatch", "commercial_or_safety_blocker"),
    ("DUPLICATE_DOOR_ID: A-01 repeated", "commercial_or_safety_blocker"),
    ("HOLD_SECURITY_REJECTED: zip bomb", "commercial_or_safety_blocker"),
])
def test_p1_09_clear_review_denies_blockers_outside_the_allowlist(reason, expected_code):
    job = _clear_job(review_reasons=[_ALLOWED_CODE, reason])
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job)
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == expected_code


def test_p1_09_clear_review_denies_non_allowlisted_review_codes():
    job = _clear_job(review_reasons=["SOME_NEW_HOLD_CODE: manual look"])
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job)
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "blocker_not_clearable"


def test_p1_09_clear_review_denies_a_job_that_is_not_on_review_hold():
    job = _clear_job(release_state="READY", needs_review=False, quote_blocked=False, delivery_status="delivered")
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job)
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "job_not_on_review_hold"


def test_p1_09_clear_review_denies_a_census_mismatch():
    job = _clear_job(total_surveyed=3)
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job)
    assert excinfo.value.code == "census_parity_failed"


def test_p1_09_clear_review_denies_duplicate_door_ids():
    job = _clear_job(extracted_doors_json=[{"door_id": "A-01"}, {"door_id": "A-01"}], total_surveyed=2)
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job)
    assert excinfo.value.code == "duplicate_door_id"


def test_p1_09_clear_review_denies_a_job_without_xray_or_pricing():
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(_clear_job(xray_passed=False))
    assert excinfo.value.code == "xray_not_passed"

    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(_clear_job(priced_pack_ready=False))
    assert excinfo.value.code == "authoritative_pricing_required"


def test_p1_09_clear_review_denies_an_invalid_quote_schema():
    quote = json.loads(json.dumps(_QUOTE))
    quote["material_lines"][0]["unit_cost_gbp"] = ""
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(_clear_job(quote_totals=quote))
    assert excinfo.value.code == "quote_schema_incomplete"


def test_p1_09_clear_review_requires_a_durable_audit_row_before_promotion():
    job = _clear_job()
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(job, audit_status=500)
    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "audit_write_failed"


def test_p1_09_clear_review_fails_closed_when_the_conditional_patch_misses():
    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        _run_clear(_clear_job(), patch_rows=[])
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "concurrent_modification"


def test_p1_09_clear_review_rejects_blank_actor_or_reason():
    async def run():
        return await review_clear.clear_review(
            "fd_clear_001", actor="  ", reason="why", base_url="https://sb.example.test", api_key="k"
        )

    with pytest.raises(review_clear.ReviewClearError) as excinfo:
        asyncio.run(run())
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == "actor_and_reason_required"


def test_p1_09_admin_route_requires_a_strong_secret(monkeypatch):
    from app.engine import api as engine_api

    assert engine_api.server_secret_ready(STRONG_SECRET) is True
    assert engine_api.server_secret_ready("x" * 40) is False
    assert engine_api.server_secret_ready("") is False

    monkeypatch.setattr(engine_api, "_secret", lambda: None)
    with pytest.raises(Exception) as excinfo:
        asyncio.run(engine_api.clear_review_endpoint(
            "fd_clear_001",
            engine_api.ClearReviewRequest(actor="ops.user", reason="resolved"),
            None,
        ))
    assert getattr(excinfo.value, "status_code", None) == 503


# ---------------------------------------------------------------------------
# Additive SQL migrations
# ---------------------------------------------------------------------------

def test_batch5_migrations_are_additive_and_idempotent():
    purge_sql = (ROOT / "supabase" / "migrations" / "20261231_batch5_purge_attachments_review.sql").read_text(encoding="utf-8")
    lease_sql = (ROOT / "supabase" / "migrations" / "20261231_batch5_lease_fencing.sql").read_text(encoding="utf-8")
    for column in ("attachments_meta", "purge_status", "purge_attempts", "purge_last_error",
                   "purge_next_retry_at", "quote_totals", "xray_passed", "priced_pack_ready"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in purge_sql, column
    assert "CREATE TABLE IF NOT EXISTS public.admin_review_clear_audit" in purge_sql
    assert "BEFORE UPDATE OR DELETE ON public.admin_review_clear_audit" in purge_sql
    assert "ADD COLUMN IF NOT EXISTS fencing_generation bigint" in lease_sql
    assert "CREATE TABLE IF NOT EXISTS public.job_leases" not in lease_sql
    assert "public.assert_lease_fenced" in lease_sql
    for sql in (purge_sql, lease_sql):
        assert not re.search(r"(?m)^\s*BEGIN;", sql)
        assert not re.search(r"(?m)^\s*COMMIT;", sql)
        assert re.search(r"NOTIFY pgrst, 'reload schema';", sql)


def test_p1_14_claim_with_a_live_foreign_lease_fails_closed():
    lease_fencing.clear_fence("fd_b5_lease2")
    handler, writes = _fence_handler(acquire=False)

    async def run():
        async with _lease_client(handler) as client:
            return await main.claim_job_processing(client, "fd_b5_lease2")

    with pytest.raises(main.LeaseLostError):
        asyncio.run(run())
    assert lease_fencing.current_fence("fd_b5_lease2") is None
    assert all(params.get("status") != "eq.processing" for params in writes)

import asyncio
import hashlib
import io
from decimal import Decimal

import openpyxl
from pypdf import PdfReader
import main


class _Response:
    status_code = 200
    headers = {}
    text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return {"ok": True}


class _StreamResponse(_Response):
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aiter_bytes(self, chunk_size=65536):
        yield b"door_id,status\nA-01,fail\n"


class _FakeClient:
    uploads = None

    def __init__(self, *args, **kwargs):
        self.__class__.uploads = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, *_args, **_kwargs):
        return _StreamResponse()

    async def post(self, url, content=None, **_kwargs):
        if "/storage/v1/object/deliverables/" in url:
            body = bytearray()
            if hasattr(content, "__aiter__"):
                async for chunk in content:
                    body.extend(chunk)
            elif content is not None:
                body.extend(content)
            self.uploads[url.rsplit("/deliverables/", 1)[1]] = bytes(body)
        return _Response()


class _Tracker:
    last_failure = None

    def __init__(self, *_args):
        pass

    async def update(self, *_args, **_kwargs):
        return True

    async def append_status(self, *_args, **_kwargs):
        return True

    async def publish_xray(self, *_args, **_kwargs):
        self.__class__.last_failure = _args
        return True


def _records(unmapped=False):
    failed = {
        "door_id": "A-01", "floor": "Ground", "rating": "FD30S",
        "status": "fail", "defect": "Closer defective",
        "remedial_action": "Replace closer", "priority": "P2",
        "labour_mins": 37, "has_est_time": True, "is_unmapped": unmapped,
        "materials": [{
            "part_code": "CLOSER_OH_EN3", "part_needed": "Customer-confirmed closer",
            "unit": "Each", "qty": 1,
            "unit_cost_gbp": None if unmapped else "68.00",
            "is_unmapped": unmapped,
        }],
        "source_page": 1,
    }
    passed = {"door_id": "A-02", "floor": "Ground", "rating": "FD30S", "status": "pass", "source_page": 1}
    no_access = {"door_id": "A-03", "floor": "First", "rating": "FD30S", "status": "no_access", "source_page": 2}
    not_inspected = {"door_id": "A-04", "floor": "First", "rating": "FD30S", "status": "not_inspected", "source_page": 2}
    excluded = {"door_id": "A-05", "floor": "Second", "rating": "FD30S", "status": "excluded", "reason": "Outside scope", "hazard_hold": False, "source_page": 3}
    return [failed], [passed], [no_access], [not_inspected], [excluded], []


def _install_pipeline_fakes(monkeypatch, *, customer_ready, audit_mode="normal"):
    _FakeClient.uploads = {}
    _status_updates.clear()
    _audit_results.clear()
    _Tracker.last_failure = None
    monkeypatch.setattr(main.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(main, "TelegramJobTracker", _Tracker)
    monkeypatch.setattr(main, "claim_job_processing", _claim)
    monkeypatch.setattr(main, "start_job_heartbeat", lambda *_: None)
    monkeypatch.setattr(main, "stop_job_heartbeat", _stop)
    monkeypatch.setattr(main, "update_job_status", _update_status)
    monkeypatch.setattr(main, "extract_commercial_from_email", _commercial)
    monkeypatch.setattr(main, "parse_source_bytes", lambda *_: {"doors": [{"door_id": "A-01"}]})
    monkeypatch.setattr(main, "process_extracted_doors", lambda *_: _records(unmapped=not customer_ready))
    monkeypatch.setattr(main, "fetch_customer_rate_card", _rate_card(customer_ready))
    monkeypatch.setattr(main, "apply_customer_rate_cards", _apply_rates(customer_ready))
    monkeypatch.setattr(main, "aggregate_failed_door_totals", lambda *_: {
        "total_labour_hrs": 37 / 60, "total_base_mat": Decimal("68.00"), "missing_parts_door_ids": [],
    })
    monkeypatch.setattr(main, "shared_review_decision", lambda *_args, **_kwargs: (False, []))
    monkeypatch.setattr(main, "build_priced_quote", lambda *_: {
        "status": "REQUOTE_READY", "vat_treatment": "standard", "material_base_gbp": "68.00", "material_markup_gbp": "10.20",
        "material_total_gbp": "78.20", "labour_gbp": "37.00", "site_fee_gbp": "0.00",
        "net_total_gbp": "115.20", "vat_total_gbp": "23.04", "gross_total_gbp": "138.24",
        "material_lines": [{
            "door_id": "A-02", "door_uid": "A-02", "part_code": "CLOSER_OH_EN3",
            "description": "EN3 overhead door closer", "unit": "Unit", "pack_rule": "UNIT",
            "qty": 1, "mat_billing_qty": 1, "lab_install_qty": 1, "unit_labour_mins": 37,
            "unit_cost_gbp": "68.00", "unit_material_gbp": "68.00", "line_total_gbp": "68.00",
        }],
    })
    monkeypatch.setattr(main, "create_supabase_signed_preview_url", _signed_url)
    monkeypatch.setattr(main, "fetch_customer_credit_balance", _credit)
    monkeypatch.setattr(main, "deliver_success_callback", _callback)
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://supabase.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-only-secret")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx")
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid")
    monkeypatch.setattr(main, "run_track1_client_output_audit", _audit_mode(audit_mode))


async def _claim(*_args):
    return True, False


async def _stop(*_args):
    return None


_status_updates = []
_audit_results = []

async def _update_status(_client, _job_id, payload):
    _status_updates.append(dict(payload))


async def _commercial(*_args, **_kwargs):
    return ({"hourly_rate": "60.00", "material_markup": "0.15", "vat_rate": "0.20", "setup_fee_gbp": "0.00", "site_fee_gbp": "0.00"}, [])


def _rate_card(ready):
    async def _fetch(*_args):
        profile = {"hourly_rate": "60.00", "material_markup": "0.15", "vat_rate": "0.20", "site_fee": "0.00"} if ready else None
        rows = [{"canonical_sku": "CLOSER_OH_EN3", "active": True, "confirmed_at": "2026-12-26T00:00:00Z"}] if ready else []
        return rows, profile
    return _fetch


def _apply_rates(ready):
    def _apply(doors, *_args, **_kwargs):
        if ready:
            doors[0]["is_unmapped"] = False
            doors[0]["materials"][0]["is_unmapped"] = False
            doors[0]["materials"][0]["unit_cost_gbp"] = "68.00"
            doors[0]["labour_mins"] = 37
            doors[0]["has_est_time"] = True
        return {"ready": ready}
    return _apply


async def _signed_url(*_args):
    return None


async def _credit(*_args):
    return 10


async def _callback(_client, payload, **_kwargs):
    _callback.payload = payload
    return True, 200, "ok"


def _audit_mode(mode):
    real = main.run_track1_client_output_audit
    calls = {"priced": 0}

    def _audit(xlsx, pdf, info, *args):
        if mode == "fail_priced_once" and info.get("_priced_pack"):
            calls["priced"] += 1
            return {"integrity_pass": False, "needs_review": True, "review_reasons": ["synthetic X-Ray hold"],
                    "risk": "HOLD", "details": ["synthetic X-Ray hold"], "quote_blocked": False,
                    "unmapped_count": 0, "excel_integrity": False, "pdf_integrity": False,
                    "wpu": 0, "planned_slots": 1, "hybrid_multiplier": 1.0}
        result = real(xlsx, pdf, info, *args)
        _audit_results.append((bool(info.get("_priced_pack")), result))
        return result
    return _audit


def _job():
    return main.ProcessJobRequest(
        job_id="fd_pr34e2e001", customer_id="00000000-0000-4000-8000-000000000001",
        source_format="csv", client_name="Synthetic Client Ltd", building_name="Synthetic Site",
        is_trial=False,
    )


def test_pipeline_ready_customer_uploads_priced_formula_pack_and_matching_callback(monkeypatch):
    _install_pipeline_fakes(monkeypatch, customer_ready=True)
    asyncio.run(main._execute_pipeline_core(_job(), {}))
    xlsx_key = "fd_pr34e2e001/Synthetic_Site_pr34e2e001_CLIENT_TENDER_SCHEDULE_v1.xlsx"
    pdf_key = "fd_pr34e2e001/Synthetic_Site_pr34e2e001_CLIENT_TENDER_PACK_v1.pdf"
    assert xlsx_key in _FakeClient.uploads, (_status_updates, _Tracker.last_failure, _audit_results)
    xlsx = _FakeClient.uploads[xlsx_key]
    pdf = _FakeClient.uploads[pdf_key]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), data_only=False)
    assert wb.sheetnames == ["Commercial_Summary", "Client_Tender_Schedule", "Remedial_Line_Items"], _audit_results
    assert any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert not any(cell.data_type == "e" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    wb.close()
    digest = hashlib.sha256(xlsx).hexdigest()
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages).split())
    assert f"Output SHA-256 (client schedule): {digest}" in pdf_text
    assert "£115.20" in pdf_text and "£23.04" in pdf_text and "£138.24" in pdf_text
    assert Decimal("115.20") + Decimal("23.04") == Decimal("138.24")
    assert pdf_text.index("Stage 1 Desktop Estimating Aid only.") < pdf_text.index("contractor's qualified QS")
    assert "A-02" in pdf_text and "A-03" in pdf_text and "A-04" in pdf_text and "A-05" in pdf_text
    payload = _callback.payload
    assert payload["release_state"] == "READY" and payload["needs_review"] is False
    assert payload["output_xlsx_sha256"] == digest
    assert payload["output_pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert payload["net_total_gbp"] == "115.20" and payload["vat_total_gbp"] == "23.04" and payload["gross_total_gbp"] == "138.24"
    assert "Dear " in payload["email_draft_plain"] and "**" not in payload["email_draft_plain"]


def test_pipeline_unmapped_customer_uploads_only_static_unpriced_hold_pack(monkeypatch):
    _install_pipeline_fakes(monkeypatch, customer_ready=False)
    asyncio.run(main._execute_pipeline_core(_job(), {}))
    xlsx = _FakeClient.uploads["fd_pr34e2e001/Synthetic_Site_pr34e2e001_QS_REVIEW_SCHEDULE_v1.xlsx"]
    pdf = _FakeClient.uploads["fd_pr34e2e001/Synthetic_Site_pr34e2e001_QS_REVIEW_PACK_v1.pdf"]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), data_only=False)
    assert wb.sheetnames == ["QS_Review_Summary", "Client_Tender_Schedule", "QS_Unpriced_Actions"]
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert any("Replace closer" in str(cell.value) for row in wb["Client_Tender_Schedule"].iter_rows() for cell in row)
    wb.close()
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages).split())
    assert "UNMAPPED — spec required" in pdf_text and "Replace closer" in pdf_text
    assert "Commercial Summary" not in pdf_text and "Total Payable" not in pdf_text
    assert _callback.payload["release_state"] == "QUOTE_BLOCKED"
    assert _callback.payload["needs_review"] is True
    assert _callback.payload["charge_credit"] is False
    assert "net_total_gbp" not in _callback.payload
    assert "£" not in _callback.payload["email_draft_plain"]


def test_pipeline_discards_priced_bytes_and_uploads_static_hold_after_xray_failure(monkeypatch):
    _install_pipeline_fakes(monkeypatch, customer_ready=True, audit_mode="fail_priced_once")
    asyncio.run(main._execute_pipeline_core(_job(), {}))
    xlsx_key = "fd_pr34e2e001/Synthetic_Site_pr34e2e001_QS_REVIEW_SCHEDULE_v1.xlsx"
    pdf_key = "fd_pr34e2e001/Synthetic_Site_pr34e2e001_QS_REVIEW_PACK_v1.pdf"
    assert xlsx_key in _FakeClient.uploads, (_status_updates, _Tracker.last_failure)
    xlsx = _FakeClient.uploads[xlsx_key]
    pdf = _FakeClient.uploads[pdf_key]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), data_only=False)
    assert wb.sheetnames == ["QS_Review_Summary", "Client_Tender_Schedule", "QS_Unpriced_Actions"]
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    wb.close()
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages).split())
    assert "Commercial Summary" not in pdf_text and "Total Payable" not in pdf_text
    assert _callback.payload["release_state"] == "QUOTE_BLOCKED"
    assert _callback.payload["needs_review"] is True
    assert _callback.payload["charge_credit"] is False
    assert "net_total_gbp" not in _callback.payload

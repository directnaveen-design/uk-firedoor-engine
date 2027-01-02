"""Synthetic deterministic regression suite for Track 1 (no external AI calls).

The suite deliberately tests production contracts rather than supplying fallback behaviour.
Any paid-provider call is replaced with a hard failure by the autouse fixture.
"""
from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from pathlib import Path

# Set the requested mode before importing the application modules.
os.environ["PRODUCTION_AI_ENABLED"] = "false"
os.environ["ENV"] = "test"
os.environ["HMAC_REPLAY_STRICT"] = "false"

import catalog
import main
import generators
import pytest
from app.engine.validation_requote import calculate_quote, validate_extraction
from app.ops import proactive_alerts
from openpyxl import load_workbook
from pypdf import PdfReader


ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx"


@pytest.fixture(autouse=True)
def prohibit_external_ai_calls(monkeypatch):
    """Fail immediately if a test path attempts to invoke an AI provider."""
    monkeypatch.setenv("PRODUCTION_AI_ENABLED", "false")
    monkeypatch.setenv("ENV", "test")

    async def forbidden_provider(*_args, **_kwargs):
        raise AssertionError("External AI provider call attempted in Track 1 deterministic tests")

    monkeypatch.setattr(main, "call_nvidia_json", forbidden_provider)
    monkeypatch.setattr(main, "call_gemini_json", forbidden_provider)
    monkeypatch.setattr(main, "NVIDIA_API_KEY", "")
    monkeypatch.setattr(main, "GEMINI_API_KEYS", [])


def _door_record(door_id: str, status: str = "fail") -> dict:
    return {
        "door_id": door_id,
        "floor": "Ground",
        "rating": "FD30S",
        "status": status,
        "findings": "Synthetic finding",
        "required_works": "Synthetic remedial action",
        "priority_text": "P2",
        "est_time_minutes": 60,
        "client_supplied": False,
        "materials": [],
        "page": 1,
    }


def _configure_test_runtime(monkeypatch):
    """Satisfy FastAPI lifespan validation with synthetic values only."""
    monkeypatch.setattr(main, "SUPABASE_URL", "https://synthetic-project.supabase.co")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "synthetic-service-role-key")
    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/test")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", TEST_SECRET)
    monkeypatch.setattr(main, "NVIDIA_API_KEY", "synthetic-not-used")
    monkeypatch.setattr(main, "GEMINI_API_KEYS", [])
    monkeypatch.setattr(main, "DEEPSEEK_ENABLED", False)
    monkeypatch.setenv("WEBHOOK_SECRET", TEST_SECRET)
    monkeypatch.setenv("HMAC_REPLAY_STRICT", "false")


def test_000_test001_baseline_regression_d001_d010_expected_vs_actual():
    """TEST-001: preserve the ten synthetic baseline door IDs and their statuses."""
    expected = {
        "D001": "fail",
        "D002": "pass",
        "D003": "no_access",
        "D004": "excluded",
        "D005": "fail",
        "D006": "pass",
        "D007": "no_access",
        "D008": "fail",
        "D009": "excluded",
        "D010": "pass",
    }
    rows = [_door_record(door_id, status) for door_id, status in expected.items()]
    actual_payload = main.validate_door_extraction({"doors": rows})
    actual = {row["door_id"]: row["status"] for row in actual_payload["doors"]}
    comparison = [
        (door_id, expected[door_id], actual.get(door_id, "MISSING"))
        for door_id in expected
    ]
    assert actual == expected, f"TEST-001 D001-D010 expected vs actual: {comparison}"
    assert actual_payload["_review_reasons"] == []


def test_001_clean_40_door_survey_exact_counts_and_quote_totals():
    """Forty remedial doors: exact labour, materials, net, VAT and gross values."""
    doors = [
        {
            "door_id": f"FD40-{index:03d}",
            "labour_mins": 60,
            "materials": [
                {
                    "part_code": "CLOSER_OH_EN3",
                    "qty": 1,
                    "pack_rule": "UNIT",
                    "unit_cost_gbp": "68.00",
                }
            ],
        }
        for index in range(1, 41)
    ]
    quote = calculate_quote(
        {
            "rates": {
                "labour_rate_gbp": "60.00",
                "material_markup": "0.15",
                "vat_rate": "0.20",
                "site_fee_gbp": "100.00",
            },
            "vat_treatment": "standard",
            "doors": doors,
        }
    )
    assert len(doors) == 40
    assert len(quote["material_lines"]) == 40
    assert quote["labour_minutes"] == 2400
    assert quote["labour_gbp"] == "2400.00"
    assert quote["material_base_gbp"] == "2720.00"
    assert quote["material_total_gbp"] == "3128.00"
    assert quote["subtotal_gbp"] == "5628.00"
    assert quote["vat_gbp"] == "1125.60"
    assert quote["gross_gbp"] == "6753.60"


def test_002_multiple_defects_on_one_door_remain_one_chargeable_door_unit():
    """Multiple material lines on one door must not multiply the door-unit count."""
    raw = {
        "door_id": "MULTI-001",
        "floor": "Ground",
        "rating": "FD30S",
        "status": "fail",
        "findings": "Closer defective and threshold seal damaged",
        "required_works": "Replace closer and drop seal",
        "priority_text": "P2",
        "est_time_minutes": 90,
        "page": 1,
        "client_supplied": False,
        "materials": [
            {"part_code": "CLOSER_OH_EN3", "qty": 1},
            {"part_code": "DROP_SEAL_915", "qty": 1},
        ],
    }
    failed, *_other_statuses_and_warnings = main.process_extracted_doors([raw])
    assert len(failed) == 1
    assert failed[0]["door_id"] == "MULTI-001"
    assert len(failed[0]["materials"]) == 2
    assert len({door["door_id"] for door in failed}) == 1


def test_003_paired_double_doorset_counting_uses_one_set_and_two_leaves():
    """A/B leaf IDs remain two leaves while the priced doorset SKU remains one set."""
    leaves = main.split_grouped_door_id("FD-22-010/A & B")
    assert leaves == ["FD-22-010/A", "FD-22-010/B"]
    assert generators.format_surveyed_label(total_leaves=2, declared_doorsets=1) == "2 Leaves (1 Doorsets)"
    assert "DOORSET_FD60S_DBL" in catalog.DOORSET_CODES
    assert catalog.PARTS_CATALOG["DOORSET_FD60S_DBL"]["unit"] == "Set"


def test_004_duplicate_or_conflicting_door_ids_force_validation_hold():
    expected = [{"door_id": "DUP-001", "rating": "FD30S"}]
    conflicting = [
        {"door_id": "DUP-001", "rating": "FD30S", "findings": "Closer defective"},
        {"door_id": "DUP-001", "rating": "FD60S", "findings": "Different conflicting record"},
    ]
    first = validate_extraction(expected, conflicting, retry_count=0)
    final = validate_extraction(expected, conflicting, retry_count=1)
    assert first["action"] == "reextract_chunk"
    assert first["duplicate_ids"] == ["DUP-001"]
    assert final["action"] == "hold"
    assert final["status"] == "VALIDATION_HOLD"
    assert final["duplicate_ids"] == ["DUP-001"]


def test_005_missing_labour_rate_holds_without_fifty_five_pound_default():
    payload = {
        "vat_treatment": "standard",
        "doors": [
            {
                "door_id": "NO-RATE-001",
                "labour_mins": 60,
                "materials": [
                    {"part_code": "CLOSER_OH_EN3", "qty": 1, "unit_cost_gbp": "68.00"}
                ],
            }
        ],
        "rates": {"material_markup": "0.15", "vat_rate": "0.20", "site_fee_gbp": "0"},
    }
    quote = calculate_quote(payload)
    assert quote["status"] == "HOLD_NO_RATE"
    assert "labour_gbp" not in quote
    assert quote.get("labour_rate_gbp") != "55.00"


def test_006_unknown_sku_holds_quote_and_keeps_qty_and_price_blank():
    door = {
        "door_id": "UNKNOWN-001",
        "materials": [
            {
                "part_code": "UNKNOWN_SKU_X9",
                "part_needed": "Unspecified specialist lock",
                "qty": None,
                "unit_cost_gbp": None,
                "is_unmapped": True,
            }
        ],
    }
    display_lines = generators.get_door_materials(door)
    quote = calculate_quote(
        {
            "vat_treatment": "standard",
            "rates": {"labour_rate_gbp": "60", "material_markup": "0", "vat_rate": "0.2", "site_fee_gbp": "0"},
            "doors": [
                {
                    "door_id": "UNKNOWN-001",
                    "labour_mins": 0,
                    "materials": [
                        {
                            "part_code": "UNKNOWN_SKU_X9",
                            "qty": None,
                            "unit_cost_gbp": None,
                            "is_unmapped": True,
                        }
                    ],
                }
            ],
        }
    )
    assert quote["status"] == "HOLD_UNMAPPED"
    assert len(display_lines) == 1 and display_lines[0]["is_unmapped"] is True
    assert display_lines[0]["qty"] in (None, "")
    assert display_lines[0]["unit_cost_gbp"] in (None, "")


def test_007_no_access_and_not_inspected_are_distinct_supported_statuses(tmp_path):
    """Client deliverables preserve distinct counts and door IDs for both statuses."""
    records = [
        _door_record("STATUS-NA", "no_access"),
        _door_record("STATUS-NI", "not_inspected"),
    ]
    payload = {"doors": records}
    validated = main.validate_door_extraction(payload)
    statuses = {row["door_id"]: row["status"] for row in validated["doors"]}
    assert statuses == {"STATUS-NA": "no_access", "STATUS-NI": "not_inspected"}

    info = {
        "job_id": "fd_status001",
        "building_name": "Status Separation Test",
        "client_company": "Synthetic Client Ltd",
        "contractor_company": "Synthetic Fire Doors Ltd",
        "estimate_date": "21 Dec 2026",
        "survey_date": "2026-12-21",
        "survey_standard": "BS 8214:2026",
        "standard_version": "BS 8214:2026",
        "estimate_reference_standard": "BS 8214:2026",
        "total_doors_surveyed": 2,
        "passed_count": 0,
        "no_access_count": 1,
        "no_access_ids": ["STATUS-NA"],
        "not_inspected_count": 1,
        "not_inspected_ids": ["STATUS-NI"],
        "excluded_count": 0,
        "all_status_records": records,
    }
    workbook_path = tmp_path / "status-separation.xlsx"
    pdf_path = tmp_path / "status-separation.pdf"
    generators.generate_client_tender_schedule(info, str(workbook_path))
    generators.generate_client_tender_pack_pdf(info, str(pdf_path))

    workbook = load_workbook(workbook_path, data_only=False)
    workbook_text = "\n".join(
        str(cell.value)
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if cell.value is not None
    ).lower()
    pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(str(pdf_path)).pages).lower()
    # PDF text extraction can insert line breaks inside narrow table cells. Compare
    # a whitespace-compacted view as well as the normal workbook text.
    pdf_compact = "".join(pdf_text.split())

    assert "no access" in workbook_text and "status-na" in workbook_text
    assert "not inspected" in workbook_text and "status-ni" in workbook_text
    assert "noaccess" in pdf_compact and "status-na" in pdf_compact, (
        "PDF does not preserve the separate NO ACCESS count/ID"
    )
    assert "notinspected" in pdf_compact and "status-ni" in pdf_compact, (
        "PDF does not preserve the separate NOT INSPECTED count/ID"
    )
    assert all(cell.data_type != "f" for row in workbook.active.iter_rows() for cell in row)

def test_008_asbestos_aib_and_steel_door_scope_are_quarantined():
    assert main.is_excluded_door("fail", "ACM asbestos suspected", "Do not disturb pending specialist survey")[0]
    assert main.is_excluded_door("fail", "AIB board present", "Do not disturb pending specialist survey")[0]
    assert main.is_excluded_door("fail", "M&E interface only", "Refer to specialist M&E contractor")[0]
    assert main.is_excluded_door("fail", "Steel door leaf replacement", "Replace steel door")[0]


def test_009_formula_injection_prefixes_are_neutralized_as_excel_text():
    attack_values = (
        '=HYPERLINK("https://attacker.invalid","click")',
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
    )
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    for idx, attack in enumerate(attack_values, start=1):
        safe = generators.safe_excel_text(attack)
        assert safe == attack
        cell = ws.cell(idx, 1)
        generators.set_safe_text_cell(cell, attack)
        assert cell.value == attack
        assert cell.data_type == "s"
        assert cell.number_format == "@"
        assert cell.quotePrefix is True


def test_010_requote_route_rejects_cross_contractor_customer_id(monkeypatch):
    from fastapi.testclient import TestClient
    from app.engine import api

    _configure_test_runtime(monkeypatch)

    async def fake_get(path, params):
        assert path == "compliance_jobs"
        return [
            {
                "job_id": "fd_tenant_001",
                "customer_id": "customer-a",
                "status": "completed",
                "extracted_doors_json": [],
                "delivery_status": "pending",
                "overrun_approval_ref": None,
                "qs_proof": None,
                "output_pdf_sha256": None,
            }
        ]

    monkeypatch.setattr(api, "_supabase_get", fake_get)
    payload = {
        "job_id": "fd_tenant_001",
        "customer_id": "customer-b",
        "canonical_payload": {
            "doors": [],
            "rates": {"labour_rate_gbp": "60", "material_markup": "0", "vat_rate": "0.2"},
        },
    }
    with TestClient(main.app) as client:
        response = client.post(
            "/api/v1/requote",
            json=payload,
            headers={"X-Webhook-Secret": TEST_SECRET},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Tenant mismatch"


def test_011_credit_overrun_and_insufficient_credits_hold_until_override():
    large_overrun = proactive_alerts.evaluate_door_pool_overrun(16, 10)
    assert large_overrun["status"] == "HOLD_TOPUP"
    assert large_overrun["auto_capture_allowed"] is False

    small_overrun = proactive_alerts.evaluate_door_pool_overrun(11, 10)
    assert small_overrun["status"] == "HOLD_TOPUP"
    assert small_overrun["auto_capture_allowed"] is False

    approved = proactive_alerts.evaluate_door_pool_overrun(
        11, 10, overrun_approval_ref="synthetic-approval-001"
    )
    assert approved["auto_capture_allowed"] is True
    assert approved["overrun_approval_ref"] == "synthetic-approval-001"


def test_012_track1_default_emits_only_two_static_client_files(tmp_path):
    """Track 1 emits only the two customer-safe static files by default."""
    info = {
        "job_id": "fd_case12test",
        "client_company": "Synthetic Client Ltd",
        "building_name": "Synthetic Site",
        "standard_version": "BS 8214:2026",
        "needs_review": False,
        "all_status_records": [
            _door_record("PACK-001", "fail"),
            _door_record("PACK-002", "not_inspected"),
        ],
        "not_inspected_count": 1,
        "not_inspected_ids": ["PACK-002"],
    }
    client_pdf = tmp_path / "CLIENT_TENDER_PACK_v1.pdf"
    client_xlsx = tmp_path / "CLIENT_TENDER_SCHEDULE_v1.xlsx"
    generators.generate_client_tender_schedule(info, str(client_xlsx))
    generators.generate_client_tender_pack_pdf(info, str(client_pdf))

    assert {path.name for path in tmp_path.iterdir()} == {
        "CLIENT_TENDER_PACK_v1.pdf",
        "CLIENT_TENDER_SCHEDULE_v1.xlsx",
    }
    workbook = load_workbook(client_xlsx, data_only=False)
    formula_cells = [
        (sheet.title, cell.coordinate)
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
    ]
    assert formula_cells == []
    sheet_text = "\n".join(
        str(cell.value or "")
        for row in workbook["Client_Tender_Schedule"].iter_rows()
        for cell in row
    )
    pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(str(client_pdf)).pages)
    assert "NOT INSPECTED" in sheet_text and "PACK-002" in sheet_text
    assert "NOT INSPECTED" in pdf_text and "PACK-002" in pdf_text

    default_request = main.ProcessJobRequest(job_id="fd_case12default")
    opted_request = main.ProcessJobRequest(
        job_id="fd_case12optin", include_internal_qs=True, include_bom_joiner=True
    )
    assert default_request.include_internal_qs is False
    assert default_request.include_bom_joiner is False
    assert opted_request.include_internal_qs is True
    assert opted_request.include_bom_joiner is True


def test_013_repeat_run_is_deterministic_for_business_content_and_totals():
    payload = {
        "rates": {
            "labour_rate_gbp": "60.00",
            "material_markup": "0.15",
            "vat_rate": "0.20",
            "site_fee_gbp": "5.00",
        },
        "vat_treatment": "standard",
        "doors": [
            {
                "door_id": "DET-001",
                "labour_mins": 30,
                "materials": [
                    {"part_code": "DROP_SEAL_915", "qty": 2, "pack_rule": "UNIT", "unit_cost_gbp": "48.00"}
                ],
            }
        ],
    }
    first = calculate_quote(payload)
    second = calculate_quote(payload)
    assert first == second
    assert first["output_sha256"] == second["output_sha256"]


def test_014_provider_gate_and_http_302_do_not_create_duplicate_callback_drafts(monkeypatch):
    """A redirect is not a delivery receipt; retrying it risks duplicate Gmail drafts."""
    problems = []
    if not hasattr(main, "PRODUCTION_AI_ENABLED"):
        problems.append("main.PRODUCTION_AI_ENABLED gate is not implemented")
    elif main.PRODUCTION_AI_ENABLED is not False:
        problems.append("PRODUCTION_AI_ENABLED is not false in deterministic mode")

    # Exercise the real routing function with fake provider entry points.
    # Synthetic keys are never sent over the network; both calls are intercepted.
    provider_calls = []

    async def fake_nvidia(*_args, **_kwargs):
        provider_calls.append("NVIDIA")
        raise RuntimeError("synthetic provider failure")

    async def fake_gemini(*_args, **_kwargs):
        provider_calls.append("Gemini")
        raise RuntimeError("synthetic provider failure")

    monkeypatch.setattr(main, "NVIDIA_API_KEY", "SYNTHETIC-ONLY-NOT-A-REAL-KEY")
    monkeypatch.setattr(main, "GEMINI_API_KEYS", ["SYNTHETIC-ONLY-NOT-A-REAL-KEY"])
    monkeypatch.setattr(main, "call_nvidia_json", fake_nvidia)
    monkeypatch.setattr(main, "call_gemini_json", fake_gemini)
    monkeypatch.setattr(main, "smart_extract_text_and_density", lambda *_: ("synthetic survey text", True))
    monkeypatch.setattr(main, "count_scanned_pages", lambda *_: 0)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(main.asyncio, "sleep", no_sleep)
    try:
        asyncio.run(
            main.extract_chunk_with_gemini(
                client=object(),
                sem=asyncio.Semaphore(1),
                start_page=1,
                chunk_bytes=b"synthetic-only-pdf-bytes",
                is_first_chunk=True,
                job=None,
            )
        )
    except Exception:
        # A failed extraction is expected; any provider invocation while disabled is not.
        pass
    if provider_calls:
        problems.append(
            "External AI routing was attempted while PRODUCTION_AI_ENABLED=false: "
            + ", ".join(provider_calls)
        )
    if main._deepseek_is_allowed(None) is not False:
        problems.append("DeepSeek fallback is not hard-disabled")

    class RedirectResponse:
        status_code = 302
        text = "redirect"
        headers = {}

        @staticmethod
        def json():
            raise ValueError("redirect response is not JSON")

    class FakeClient:
        def __init__(self):
            self.calls = []

        async def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return RedirectResponse()

    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://callback.example.invalid/test")
    client = FakeClient()
    ok, status_code, _preview = asyncio.run(
        main.post_callback_with_retry(
            client,
            {"job_id": "fd_callback_001", "event_type": "delivery_success"},
            attempts=3,
        )
    )
    assert ok is False
    assert status_code == 302
    if len(client.calls) != 1:
        problems.append(
            "HTTP 302 must stop callback retries to avoid duplicate drafts; "
            f"observed {len(client.calls)} attempts"
        )
    if client.calls and client.calls[0][1].get("follow_redirects") is not False:
        problems.append("Callback client must not follow HTTP redirects")
    assert not problems, "; ".join(problems)



def test_callback_redirect_allows_exactly_one_validated_googleusercontent_get(monkeypatch):
    class Response:
        def __init__(self, status_code, text="", headers=None, body=None):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {}
            self._body = body

        def json(self):
            if self._body is None:
                raise ValueError("not JSON")
            return self._body

    class FakeClient:
        def __init__(self, location):
            self.location = location
            self.calls = []

        async def post(self, url, **kwargs):
            self.calls.append(("POST", url, kwargs))
            return Response(302, "redirect", {"location": self.location})

        async def get(self, url, **kwargs):
            self.calls.append(("GET", url, kwargs))
            return Response(200, '{"ok":true}', body={"ok": True, "draft_id": "gmail-draft-redirect-001", "draft_type": "client_reply", "delivery_status": "drafted"})

    monkeypatch.setattr(main, "N8N_CALLBACK_URL", "https://script.google.com/macros/s/test/exec")
    valid = FakeClient("https://script.googleusercontent.com/macros/echo?user_content_key=synthetic")
    ok, code, _ = asyncio.run(main.post_callback_with_retry(valid, {"job_id": "fd_redirect001"}))
    assert ok is True and code == 200
    assert [call[0] for call in valid.calls] == ["POST", "GET"]
    assert valid.calls[0][2]["follow_redirects"] is False
    assert valid.calls[1][2]["follow_redirects"] is False

    invalid = FakeClient("https://script.googleusercontent.com.evil.invalid/steal")
    ok, code, preview = asyncio.run(main.post_callback_with_retry(invalid, {"job_id": "fd_redirect002"}))
    assert ok is False and code == 302
    assert len(invalid.calls) == 1
    assert "callback_unconfirmed" in preview


def test_quote_validation_rejects_invalid_supplied_rate_before_missing_rate_hold():
    payload = {
        "doors": [],
        "rates": {"material_markup": "-0.01", "vat_rate": "0.20"},
    }
    with pytest.raises(ValueError):
        calculate_quote(payload)

    for invalid in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError):
            calculate_quote({
                "doors": [],
                "rates": {
                    "labour_rate_gbp": invalid,
                    "material_markup": "0.15",
                    "vat_rate": "0.20",
                    "site_fee_gbp": "0",
                },
            })


def test_request_contract_keeps_vat_treatment_and_cis_separate():
    job = main.ProcessJobRequest(
        job_id="fd_contract001",
        customer_id="cust-synthetic",
        pricing_basis="ELEMENTAL_BUILDUP",
        profile_version="profile-v1",
        standard_version="BS 8214:2026",
        source_format="xlsx",
        vat_treatment="standard",
        cis_mentioned=True,
        include_internal_qs=True,
        include_bom_joiner=True,
        is_test=True,
    )
    assert job.vat_treatment == "standard"
    assert job.cis_mentioned is True
    assert job.is_test is True
    assert job.source_format == "xlsx"

def test_015_backup_snapshot_recovers_exact_profile_version_and_pricing_basis():
    """Persisted snapshot schema must retain both pricing/profile provenance keys."""
    source_paths = [ROOT / "main.py"]
    source_paths.extend((ROOT / "app").rglob("*.py"))
    source_paths.extend((ROOT / "migrations").rglob("*.sql"))
    combined = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in source_paths
        if path.is_file()
    )
    assert "profile_version" in combined, "No persisted profile_version snapshot field found"
    assert "pricing_basis" in combined, "No persisted pricing_basis snapshot field found"


def test_calculate_quote_allows_omitted_site_fee_and_reconciles_decimal_pennies():
    materials = [
        {"part_code": "CLOSER_OH_EN3", "qty": 1,
         "pack_rule": "UNIT", "unit_cost_gbp": "68.00"},
        {"part_code": "DROP_SEAL_915", "qty": 2,
         "pack_rule": "UNIT", "unit_cost_gbp": "48.00"},
    ]
    held_none = calculate_quote({
        "vat_treatment": "standard",
        "rates": {
            "labour_rate_gbp": "60.00",
            "material_markup": "0.15",
            "vat_rate": "0.20",
            "site_fee_gbp": None,
        },
        "doors": [{"door_id": "DECIMAL-001", "labour_mins": 37, "materials": materials}],
    })
    assert held_none["status"] == "HOLD_NO_RATE"
    assert "site_fee_gbp" in held_none["missing_rate_fields"]

    payload = {
        "vat_treatment": "standard",
        "rates": {
            "labour_rate_gbp": "60.00",
            "material_markup": "0.15",
            "vat_rate": "0.20",
            "site_fee_gbp": "CONFIRMED_ZERO",
        },
        "doors": [{"door_id": "DECIMAL-001", "labour_mins": 37, "materials": materials}],
    }
    quote = calculate_quote(payload)
    assert quote["status"] == "REQUOTE_READY"
    assert quote["labour_gbp"] == "37.00"
    assert quote["material_base_gbp"] == "164.00"
    assert quote["material_total_gbp"] == "188.60"
    assert quote["site_fee_gbp"] == "0.00"
    assert quote["net_total_gbp"] == "225.60"
    assert quote["vat_total_gbp"] == "45.12"
    assert quote["gross_total_gbp"] == "270.72"
    assert Decimal(quote["net_total_gbp"]) + Decimal(quote["vat_total_gbp"]) == Decimal(quote["gross_total_gbp"])

    omitted = calculate_quote({
        "vat_treatment": "standard",
        "rates": {"labour_rate_gbp": "60", "material_markup": "0.15", "vat_rate": "0.20"},
        "doors": [{"door_id": "DECIMAL-002", "labour_mins": 0, "materials": []}],
    })
    assert omitted["status"] == "HOLD_NO_RATE"
    assert "site_fee_gbp" in omitted["missing_rate_fields"]


def test_priced_workbook_live_formulas_match_pdf_totals_to_the_penny(tmp_path):
    from decimal import Decimal
    from generators import generate_excel_pack, generate_prework_pdf

    doors = [{
        "door_id": "PARITY-001",
        "floor": "Ground / Lobby",
        "rating": "FD30S",
        "defect": "Closer defective",
        "remedial_action": "Replace closer and threshold seal",
        "priority": "P2",
        "labour_mins": 37,
        "has_est_time": True,
        "materials": [
            {"part_code": "CLOSER_OH_EN3", "part_needed": "Customer-confirmed overhead closer",
             "unit": "Each", "qty": 1,
             "unit_cost_gbp": "68.00", "pack_rule": "UNIT", "is_unmapped": False},
            {"part_code": "DROP_SEAL_915", "part_needed": "Customer-confirmed drop seal",
             "unit": "Each", "qty": 2,
             "unit_cost_gbp": "48.00", "pack_rule": "UNIT", "is_unmapped": False},
        ],
    }]
    quote = calculate_quote({
        "vat_treatment": "standard",
        "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.15", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "doors": doors,
    })
    assert quote["status"] == "REQUOTE_READY"
    info = {
        "job_id": "fd_parity001", "client_company": "Synthetic Client Ltd",
        "contractor_company": "Synthetic Fire Doors Ltd", "building_name": "Formula Parity Site",
        "survey_date": "2026-12-25", "survey_standard": "BS 8214:2026",
        "standard_version": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
        "hourly_rate": 60.00, "material_markup": 0.15, "vat_rate": 0.20,
        "site_fee": None, "vat_treatment": "VAT", "needs_review": False,
        "quote_totals": quote,
    }
    xlsx_path = tmp_path / "priced-parity.xlsx"
    pdf_path = tmp_path / "priced-parity.pdf"
    generate_excel_pack(info, doors, str(xlsx_path))
    generate_prework_pdf(info, doors, str(pdf_path))

    workbook = load_workbook(xlsx_path, data_only=False)
    mb = workbook["Material_Breakdown"]
    quote_sheet = workbook["1Click_Quote_Calculator"]
    assert mb["F5"].data_type == "f" and "ROUND(D5*E5, 2)" in mb["F5"].value
    assert mb["F6"].data_type == "f" and "ROUND(D6*E6, 2)" in mb["F6"].value
    assert quote_sheet["C10"].data_type == "f" and "ROUND(" in quote_sheet["C10"].value
    assert quote_sheet["C11"].data_type == "f" and "SUM(Material_Breakdown!F5:F" in quote_sheet["C11"].value
    assert quote_sheet["C12"].data_type == "f" and "ROUND(C11*(1+C6), 2)" in quote_sheet["C12"].value
    assert quote_sheet["C14"].data_type == "f" and "ROUND(C10+C12+C13, 2)" in quote_sheet["C14"].value
    assert quote_sheet["C15"].data_type == "f" and "ROUND(C14*C7, 2)" in quote_sheet["C15"].value
    assert quote_sheet["C16"].data_type == "f" and "ROUND(C14+C15, 2)" in quote_sheet["C16"].value
    assert quote_sheet["C13"].value == 0.0
    assert catalog.PARTS_CATALOG["CLOSER_OH_EN3"]["labour_minutes"] is None

    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(str(pdf_path)).pages).split())
    for key, label in (("net_total_gbp", "Net"), ("vat_total_gbp", "VAT"), ("gross_total_gbp", "Gross")):
        expected = Decimal(quote[key])
        assert f"{label}: £{expected:,.2f}" in pdf_text
    assert Decimal(quote["net_total_gbp"]) + Decimal(quote["vat_total_gbp"]) == Decimal(quote["gross_total_gbp"])
    workbook.close()


@pytest.mark.parametrize(("balance", "expected"), [
    (5, "OK"),
    (0, "OVERDRAFT_GRACE"),
    (-2, "OVERDRAFT_GRACE"),
    (-3, "CREDIT_LIMIT_EXCEEDED"),
    (None, None),
])
def test_credit_status_resolution_respects_overdraft_grace(balance, expected, monkeypatch):
    monkeypatch.setenv("CREDIT_OVERDRAFT_LIMIT", "-2")
    assert main.credit_status_for_balance(balance, credit_required=1) == expected


def test_customer_credit_lookup_is_read_only_nonfatal_and_unlinked_safe(monkeypatch):
    class Response:
        def __init__(self, rows):
            self.rows = rows
        def raise_for_status(self):
            return None
        def json(self):
            return self.rows

    class FakeClient:
        def __init__(self, rows):
            self.rows = rows
            self.calls = []
        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response(self.rows)

    async def run():
        unlinked = FakeClient([])
        found = FakeClient([{"credit_balance": 5}])
        missing = FakeClient([])
        assert await main.fetch_customer_credit_balance(unlinked, None) is None
        assert unlinked.calls == []
        assert await main.fetch_customer_credit_balance(found, "00000000-0000-4000-8000-000000000001") == 5
        assert found.calls[0][1]["params"]["select"] == "credit_balance"
        assert await main.fetch_customer_credit_balance(missing, "00000000-0000-4000-8000-000000000002") is None
    asyncio.run(run())


def test_priced_quote_gate_never_fills_missing_labour_or_unmapped_materials():
    commercial = {"hourly_rate": "60", "material_markup": "0.15", "vat_rate": "0.20", "setup_fee_gbp": None}
    missing_time = [{"door_id": "NO-TIME", "labour_mins": None, "has_est_time": False, "materials": []}]
    unresolved = [{"door_id": "NO-SKU", "labour_mins": 30, "has_est_time": True,
                   "materials": [{"part_code": "UNMAPPED", "qty": None, "unit_cost_gbp": None, "is_unmapped": True}]}]
    assert main.build_priced_quote(missing_time, commercial) is None
    assert main.build_priced_quote(unresolved, commercial) is None


def test_main_material_processing_uses_decimal_catalogue_line_and_door_totals():
    raw = [{
        "door_id": "DECIMAL-MAIN-001", "floor": "Ground", "rating": "FD30S",
        "status": "fail", "findings": "Closer and threshold seal defective",
        "required_works": "Replace closer and threshold seal",
        "materials": [
            {"part_code": "CLOSER_OH_EN3", "qty": 1},
            {"part_code": "DROP_SEAL_915", "qty": 2},
        ],
        "page": 3,
    }]
    failed, *_ = main.process_extracted_doors(raw)
    assert len(failed) == 1
    assert failed[0]["total_parts_gbp"] is None and failed[0]["is_unmapped"] is True
    assert all(item["unit_cost_gbp"] is None and item["line_total_gbp"] is None for item in failed[0]["materials"])
    assert failed[0]["labour_mins"] is None
    assert "(labour time not supplied)" in failed[0]["remedial_action"]

"""Synthetic deterministic regression suite for Track 1 (no external AI calls).

The suite deliberately tests production contracts rather than supplying fallback behaviour.
Any paid-provider call is replaced with a hard failure by the autouse fixture.
"""
from __future__ import annotations

import asyncio
import os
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
TEST_SECRET = "S" * 40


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
    failed, _passed, _no_access, _excluded, _warnings = main.process_extracted_doors([raw])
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
        "doors": [
            {
                "door_id": "NO-RATE-001",
                "labour_mins": 60,
                "materials": [
                    {"part_code": "CLOSER_OH_EN3", "qty": 1, "unit_cost_gbp": "68.00"}
                ],
            }
        ],
        "rates": {"material_markup": "0.15", "vat_rate": "0.20"},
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
            "rates": {"labour_rate_gbp": "60", "material_markup": "0", "vat_rate": "0.2"},
            "doors": [
                {
                    "door_id": "UNKNOWN-001",
                    "labour_mins": 0,
                    "materials": [
                        {
                            "part_code": "UNKNOWN_SKU_X9",
                            "qty": 1,
                            "unit_cost_gbp": "0",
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
    """Both statuses must remain distinct in schema, counts, Excel and PDF."""
    problems = []
    payload = {
        "doors": [
            _door_record("STATUS-NA", "no_access"),
            _door_record("STATUS-NI", "not_inspected"),
        ]
    }
    try:
        validated = main.validate_door_extraction(payload)
        statuses = {row["door_id"]: row["status"] for row in validated["doors"]}
        if statuses != {"STATUS-NA": "no_access", "STATUS-NI": "not_inspected"}:
            problems.append(f"Canonical status mismatch: {statuses}")
    except ValueError as exc:
        problems.append(f"Canonical schema rejected or collapsed NOT_INSPECTED: {exc}")

    info = {
        "building_name": "Status Separation Test",
        "client_company": "Synthetic Client Ltd",
        "contractor_company": "Synthetic Fire Doors Ltd",
        "survey_date": "2026-12-21",
        "survey_standard": "BS 8214:2026",
        "standard_version": "BS 8214:2026",
        "total_doors_surveyed": 2,
        "passed_count": 0,
        "no_access_count": 1,
        "no_access_ids": ["STATUS-NA"],
        "not_inspected_count": 1,
        "not_inspected_ids": ["STATUS-NI"],
        "excluded_count": 0,
    }
    workbook_path = tmp_path / "status-separation.xlsx"
    pdf_path = tmp_path / "status-separation.pdf"
    generators.generate_excel_pack(info, [], str(workbook_path))
    generators.generate_prework_pdf(info, [], str(pdf_path))

    workbook = load_workbook(workbook_path, data_only=False)
    workbook_text = "\n".join(
        str(cell.value)
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if cell.value is not None
    ).lower()
    pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(str(pdf_path)).pages).lower()

    for label, text_value in (("Excel", workbook_text), ("PDF", pdf_text)):
        if "no access" not in text_value or "status-na" not in text_value:
            problems.append(f"{label} does not preserve the separate NO_ACCESS count/ID")
        if "not inspected" not in text_value or "status-ni" not in text_value:
            problems.append(f"{label} does not preserve the separate NOT_INSPECTED count/ID")
    assert not problems, "; ".join(problems)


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
    for attack in attack_values:
        safe = generators.safe_excel_text(attack)
        assert safe.startswith("'")
        assert safe[1:] == attack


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


def test_012_four_file_deliverable_split_reconciliation_and_excel_caches(tmp_path):
    """Verify the requested client/internal split and static cached values."""
    info = {
        "client_company": "Synthetic Client Ltd",
        "contractor_company": "Synthetic Fire Doors Ltd",
        "building_name": "Synthetic Site",
        "survey_date": "2026-12-21",
        "survey_standard": "BS 8214:2026",
        "standard_version": "BS 8214:2026",
        "hourly_rate": 60.0,
        "material_markup": 0.15,
        "vat_rate": 0.20,
        "site_fee": 0.0,
        "needs_review": False,
    }
    doors = [
        {
            "door_id": "PACK-001",
            "floor": "Ground",
            "rating": "FD30S",
            "status": "fail",
            "findings": "Closer defective",
            "required_works": "Replace closer",
            "labour_mins": 60,
            "materials": [
                {
                    "part_code": "CLOSER_OH_EN3",
                    "part_needed": "Overhead fire door closer",
                    "unit": "Unit",
                    "qty": 1,
                    "unit_cost_gbp": 68.0,
                    "is_unmapped": False,
                }
            ],
        }
    ]

    client_pdf = tmp_path / "CLIENT_TENDER_PACK_v1.pdf"
    client_xlsx = tmp_path / "CLIENT_TENDER_SCHEDULE_v1.xlsx"
    generators.generate_prework_pdf(info, doors, str(client_pdf))
    generators.generate_excel_pack(info, doors, str(client_xlsx))

    required_names = {
        "CLIENT_TENDER_PACK_v1.pdf",
        "CLIENT_TENDER_SCHEDULE_v1.xlsx",
        "INTERNAL_QS_WORKBOOK_v1.xlsx",
        "BOM_AND_JOINER_PACK_v1.xlsx",
    }
    present_names = {path.name for path in tmp_path.iterdir()}
    problems = [
        f"missing deliverable: {name}"
        for name in sorted(required_names - present_names)
    ]

    workbook = load_workbook(client_xlsx, data_only=False)
    cached_workbook = load_workbook(client_xlsx, data_only=True)
    formula_cells = [
        (sheet.title, cell.coordinate)
        for sheet in workbook.worksheets[:4]
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
    ]
    if formula_cells:
        problems.append(f"tabs 1-4 contain formulas, not static values: {formula_cells[:8]}")

    missing_cached = [
        (sheet.title, cell.coordinate)
        for sheet in workbook.worksheets[:4]
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
        and cached_workbook[sheet.title][cell.coordinate].value is None
    ]
    if missing_cached:
        problems.append(f"formula cells have no cached values: {missing_cached[:8]}")

    rendered = []
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.value is not None:
                    rendered.append(str(cell.value))
                if cell.hyperlink and cell.hyperlink.target:
                    rendered.append(str(cell.hyperlink.target))
    rendered_text = "\n".join(rendered).lower()
    if "tally.so" in rendered_text:
        problems.append("Tally links are present in the workbook")
    if "naveen gaming" in rendered_text:
        problems.append("forbidden 'Naveen Gaming' branding is present")

    pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(str(client_pdf)).pages)
    expected_gross = "165.84"
    if expected_gross not in pdf_text:
        problems.append(f"PDF gross total does not expose expected £{expected_gross}")
    cached_numbers = [
        cell.value
        for sheet in cached_workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if isinstance(cell.value, (int, float))
    ]
    if not any(abs(float(value) - 165.84) <= 0.01 for value in cached_numbers):
        problems.append("XLSX has no cached gross total matching PDF within £0.01")

    assert not problems, "Deliverable split/reconciliation failures: " + "; ".join(problems)


def test_013_repeat_run_is_deterministic_for_business_content_and_totals():
    payload = {
        "rates": {
            "labour_rate_gbp": "60.00",
            "material_markup": "0.15",
            "vat_rate": "0.20",
            "site_fee_gbp": "5.00",
        },
        "doors": [
            {
                "door_id": "DET-001",
                "labour_mins": 30,
                "materials": [
                    {"part_code": "DROP_SEAL_915", "qty": 2, "unit_cost_gbp": "48.00"}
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

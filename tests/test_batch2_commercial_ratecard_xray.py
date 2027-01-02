"""Batch 2 (PR #44) regression suite: commercial math, rate-card integrity, re-quote & X-Ray hardening."""
from __future__ import annotations

import asyncio
import copy
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader

import app.engine.api as engine_api
import generators
import main
from app.engine.validation_requote import (
    calculate_quote,
    is_explicit_site_fee,
    normalise_vat_treatment,
)

ROOT = Path(__file__).resolve().parents[1]
CUST_A = "00000000-0000-4000-8000-0000000000aa"


def _rate_row(
    sku: str,
    *,
    customer_id: str = CUST_A,
    description: str = "Grade 13 Fire Hinge",
    unit: str = "Each",
    rate: str = "12.50",
    minutes: int = 15,
    aliases: list[str] | None = None,
    pack_rule: str | None = "UNIT",
    pack_size: int | None = None,
    allow_zero_rate: bool = False,
) -> dict:
    row = {
        "customer_id": customer_id,
        "canonical_sku": sku,
        "match_aliases": aliases or [],
        "description": description,
        "unit": unit,
        "unit_material_rate_gbp": rate,
        "labour_minutes": minutes,
        "active": True,
        "confirmed_at": "2026-12-30T10:00:00Z",
    }
    if pack_rule is not None:
        row["pack_rule"] = pack_rule
    if pack_size is not None:
        row["pack_size"] = pack_size
    if allow_zero_rate:
        row["allow_zero_rate"] = True
    return row


def _commercial(
    *,
    hourly_rate: str = "60.00",
    material_markup: str = "0.15",
    vat_rate: str = "0.20",
    vat_treatment: str | None = "standard",
    setup_fee_gbp: object = "CONFIRMED_ZERO",
) -> dict:
    return {
        "hourly_rate": hourly_rate,
        "material_markup": material_markup,
        "vat_rate": vat_rate,
        "vat_treatment": vat_treatment,
        "setup_fee_gbp": setup_fee_gbp,
        "cis_mentioned": False,
        "client_show_markup": False,
    }


# ---------------------------------------------------------------------------
# P5-01: Canonical material_lines schema & READY XLSX contract
# ---------------------------------------------------------------------------

def test_p5_01_canonical_material_lines_schema_and_pre_ready_gate():
    doors = [
        {
            "door_id": "D-01",
            "door_uid": "D-01",
            "status": "fail",
            "findings": "Door rubbing on frame",
            "required_works": "Ease and adjust door leaf",
            "materials": [
                {
                    "part_code": "LABOUR_EASE_ADJUST",
                    "part_needed": "Ease and adjust",
                    "qty": 1,
                    "unit": "Adjustment",
                }
            ],
        }
    ]
    rows = [
        _rate_row(
            "LABOUR_EASE_ADJUST",
            description="Ease and adjust door leaf",
            unit="Adjustment",
            rate="0.00",
            minutes=30,
        )
    ]
    res = main.apply_customer_rate_cards(doors, rows, CUST_A)
    assert res["ready"] is True

    quote = main.build_priced_quote(doors, _commercial())
    assert quote is not None
    assert quote["status"] == "REQUOTE_READY"
    assert main.validate_ready_material_lines_schema(quote) == []

    line = quote["material_lines"][0]
    for field in ("description", "unit", "pack_rule", "unit_labour_mins"):
        assert field in line and line[field] not in (None, "")
    assert line["part_code"] == "LABOUR_EASE_ADJUST"
    assert line["unit_cost_gbp"] == "0.00"
    assert line["unit_labour_mins"] == 30

    broken = copy.deepcopy(quote)
    broken["material_lines"][0].pop("unit_labour_mins")
    errs = main.validate_ready_material_lines_schema(broken)
    assert any("unit_labour_mins" in e for e in errs)

    with pytest.raises(ValueError, match="unit_labour_mins"):
        generators._collect_ready_line_items({"quote_totals": broken}, doors)


# ---------------------------------------------------------------------------
# P4-01 / P5-10: Strict rate-card unit compatibility
# ---------------------------------------------------------------------------

def test_p4_01_p5_10_strict_rate_card_unit_compatibility():
    rows = [
        _rate_row("HINGE_G13", unit="Each", rate="8.00", minutes=10),
        _rate_row("SEAL_2100", unit="Length (2.1m)", rate="15.00", minutes=15),
        _rate_row("CLOSER_KIT", unit="Unit", rate="45.00", minutes=30),
    ]
    # Exact canonical equivalents pass (ea -> Each, no. -> Each, unit -> Each).
    for eq_unit in ("ea", "no.", "unit"):
        doors_ok = [{"door_id": "D-OK", "materials": [{"part_code": "HINGE_G13", "qty": 2, "unit": eq_unit}]}]
        out = main.apply_customer_rate_cards(doors_ok, rows, CUST_A)
        assert out["ready"] is True, f"Expected compatible unit {eq_unit}"

    # Mismatches fail closed and add blocking review_reason.
    for sku, bad_unit in (
        ("HINGE_G13", "Pair"),
        ("SEAL_2100", "Metre"),
        ("CLOSER_KIT", "Set"),
        ("SEAL_2100", "Length (2.4m)"),
    ):
        doors_bad = [{"door_id": "D-BAD", "materials": [{"part_code": sku, "qty": 2, "unit": bad_unit}]}]
        out = main.apply_customer_rate_cards(doors_bad, rows, CUST_A)
        assert out["ready"] is False
        assert out["release_state"] == "QUOTE_BLOCKED"
        assert doors_bad[0]["materials"][0]["is_unmapped"] is True
        assert doors_bad[0]["materials"][0]["unit_cost_gbp"] is None
        assert "unit mismatch" in doors_bad[0]["materials"][0]["review_reason"].lower()
        assert any("unit mismatch" in r.lower() for r in out["review_reasons"])


# ---------------------------------------------------------------------------
# P5-02 / P4-14: Pack pricing migration & fail-closed CEIL_PACK
# ---------------------------------------------------------------------------

def test_p5_02_p4_14_pack_pricing_migration_and_fail_closed_ceil_pack():
    mig = ROOT / "supabase" / "migrations" / "20261231_customer_rate_cards_pack_pricing.sql"
    assert mig.is_file()
    sql = mig.read_text(encoding="utf-8").lower()
    assert "add column if not exists pack_rule text" in sql
    assert "add column if not exists pack_size integer" in sql
    assert "add column if not exists allow_zero_rate boolean" in sql
    assert "customer_rate_cards_ceil_pack_requires_size_check" in sql
    assert "notify pgrst, 'reload schema'" in sql

    # Missing or invalid pack_size on CEIL_PACK must fail closed in apply_customer_rate_cards.
    for bad_size in (None, "", 0, -2, 1.5, True, "bad"):
        rows = [_rate_row("HINGE_PK3", unit="Pack", rate="30.00", minutes=10, pack_rule="CEIL_PACK", pack_size=bad_size)]
        doors = [{"door_id": "D-PK", "materials": [{"part_code": "HINGE_PK3", "qty": 4, "unit": "Pack"}]}]
        out = main.apply_customer_rate_cards(doors, rows, CUST_A)
        assert out["ready"] is False, f"Expected fail-closed for pack_size={bad_size!r}"
        assert doors[0]["materials"][0]["is_unmapped"] is True

    # Missing pack_size on CEIL_PACK must also fail closed in calculate_quote.
    q = calculate_quote({
        "vat_treatment": "standard",
        "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.10", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "doors": [{"door_id": "D-PK", "labour_mins": 20, "materials": [{"part_code": "HINGE_PK3", "qty": 4, "pack_rule": "CEIL_PACK", "unit_cost_gbp": "30.00"}]}],
    })
    assert q["status"] == "HOLD_UNMAPPED"
    assert q["quote_blocked"] is True


# ---------------------------------------------------------------------------
# P5-03: Explicit VAT treatment — zero silent default to standard
# ---------------------------------------------------------------------------

def test_p5_03_explicit_vat_treatment_and_exempt_distinct():
    assert normalise_vat_treatment("standard") == "standard"
    assert normalise_vat_treatment("drc_20") == "drc_20"
    assert normalise_vat_treatment("not_vat_registered") == "not_vat_registered"
    assert normalise_vat_treatment("exempt") == "exempt"
    assert normalise_vat_treatment("exempt") != normalise_vat_treatment("not_vat_registered")

    with pytest.raises(ValueError, match="explicitly specified"):
        normalise_vat_treatment(None)
    with pytest.raises(ValueError, match="explicitly specified"):
        normalise_vat_treatment("   ")

    base_payload = {
        "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.10", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "doors": [{"door_id": "D-1", "labour_mins": 60, "materials": []}],
    }
    q_missing = calculate_quote(base_payload)
    assert q_missing["status"] == "HOLD_VAT_TREATMENT"
    assert q_missing["quote_blocked"] is True

    q_exempt = calculate_quote({**base_payload, "vat_treatment": "exempt"})
    assert q_exempt["status"] == "HOLD_VAT_EXEMPT"
    assert q_exempt["vat_treatment"] == "exempt"
    assert q_exempt["quote_blocked"] is True

    assert main.build_priced_quote(
        [{"door_id": "D-1", "labour_mins": 60, "has_est_time": True, "materials": []}],
        _commercial(vat_treatment=None),
    ) is None
    assert main.build_priced_quote(
        [{"door_id": "D-1", "labour_mins": 60, "has_est_time": True, "materials": []}],
        _commercial(vat_treatment="exempt"),
    ) is None


# ---------------------------------------------------------------------------
# P5-04: Unified pre-generation site_fee gate
# ---------------------------------------------------------------------------

def test_p5_04_unified_site_fee_gate():
    assert is_explicit_site_fee("CONFIRMED_ZERO") is True
    assert is_explicit_site_fee("0") is True
    assert is_explicit_site_fee("150.00") is True
    assert is_explicit_site_fee(None) is False
    assert is_explicit_site_fee("") is False
    assert is_explicit_site_fee(-10) is False
    assert is_explicit_site_fee(True) is False

    q = calculate_quote({
        "vat_treatment": "standard",
        "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.10", "vat_rate": "0.20"},
        "doors": [{"door_id": "D-1", "labour_mins": 60, "materials": []}],
    })
    assert q["status"] == "HOLD_NO_RATE"
    assert "site_fee_gbp" in q["missing_rate_fields"]

    assert main.build_priced_quote(
        [{"door_id": "D-1", "labour_mins": 60, "has_est_time": True, "materials": []}],
        _commercial(setup_fee_gbp=None),
    ) is None
    assert main.build_priced_quote(
        [{"door_id": "D-1", "labour_mins": 60, "has_est_time": True, "materials": []}],
        _commercial(setup_fee_gbp=""),
    ) is None


# ---------------------------------------------------------------------------
# P5-05: Atomic deep-scrub on READY -> QUOTE_BLOCKED demotion
# ---------------------------------------------------------------------------

def test_p5_05_atomic_deep_scrub_on_demotion():
    failed_doors = [
        {
            "door_id": "FD-01",
            "door_uid": "FD-01",
            "status": "fail",
            "unit_cost_gbp": "12.50",
            "unit_material_rate_gbp": "12.50",
            "line_total_gbp": "25.00",
            "material_total_gbp": "28.75",
            "total_parts_gbp": "25.00",
            "labour_cost_gbp": "30.00",
            "door_total_gbp": "58.75",
            "materials": [
                {
                    "part_code": "HINGE_G13",
                    "part_needed": "Hinge",
                    "qty": 2,
                    "mat_billing_qty": 2,
                    "lab_install_qty": 2,
                    "unit_labour_mins": 15,
                    "unit_cost_gbp": "12.50",
                    "unit_material_rate_gbp": "12.50",
                    "line_total_gbp": "25.00",
                    "pack_rule": "UNIT",
                    "pack_size": 1,
                }
            ],
        }
    ]
    b_info = {
        "_priced_pack": True,
        "release_state": "READY",
        "quote_totals": {"net_total_gbp": "100.00", "vat_total_gbp": "20.00", "gross_total_gbp": "120.00"},
        "hourly_rate": "60.00",
        "material_markup": "0.15",
        "material_markup_pct": "15",
        "setup_fee_gbp": "0.00",
        "site_fee": "0.00",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
        "all_status_records": failed_doors,
    }
    clean_b, clean_doors = main.scrub_financial_fields_for_hold(b_info, failed_doors)

    # Original objects are untouched (atomic deep copy).
    assert "quote_totals" in b_info
    assert failed_doors[0]["unit_cost_gbp"] == "12.50"

    assert clean_b["_priced_pack"] is False
    assert clean_b["release_state"] == "QUOTE_BLOCKED"
    assert clean_b["needs_review"] is True
    for k in ("quote_totals", "hourly_rate", "material_markup", "setup_fee_gbp", "site_fee", "vat_rate", "vat_treatment"):
        assert k not in clean_b
    for k in ("unit_cost_gbp", "unit_material_rate_gbp", "line_total_gbp", "material_total_gbp", "total_parts_gbp", "labour_cost_gbp", "door_total_gbp"):
        assert k not in clean_doors[0]
        assert k not in clean_b["all_status_records"][0]
    for k in ("unit_cost_gbp", "unit_material_rate_gbp", "line_total_gbp", "mat_billing_qty", "lab_install_qty", "unit_labour_mins", "pack_rule", "pack_size"):
        assert k not in clean_doors[0]["materials"][0]


# ---------------------------------------------------------------------------
# P5-06: Harden internal /api/v1/requote
# ---------------------------------------------------------------------------

def test_p5_06_requote_api_enforces_release_state_and_authoritative_rates(monkeypatch):
    monkeypatch.setenv("INTERNAL_WEBHOOK_SECRET", "test-secret")
    app = FastAPI()
    app.include_router(engine_api.router)
    client = TestClient(app)

    saved_doors = [{"door_id": "FD-01", "labour_mins": 30, "materials": [{"part_code": "HINGE_G13", "qty": 2, "unit_cost_gbp": "1.00"}]}]

    async def _fake_get_blocked(path, params):
        return [{
            "job_id": "job-1",
            "customer_id": CUST_A,
            "status": "completed",
            "release_state": "QUOTE_BLOCKED",
            "quote_blocked": True,
            "needs_review": True,
            "extracted_doors_json": saved_doors,
        }]

    monkeypatch.setattr(engine_api, "_supabase_get", _fake_get_blocked)
    r = client.post(
        "/api/v1/requote",
        headers={"X-Webhook-Secret": "test-secret"},
        json={"job_id": "job-1", "customer_id": CUST_A, "canonical_payload": {"doors": saved_doors}},
    )
    assert r.status_code == 409

    async def _fake_get_ready(path, params):
        if path == "compliance_jobs":
            return [{
                "job_id": "job-2",
                "customer_id": CUST_A,
                "status": "completed",
                "release_state": "READY",
                "quote_blocked": False,
                "needs_review": False,
                "extracted_doors_json": saved_doors,
            }]
        if path == "contractor_profiles":
            return [{
                "customer_id": CUST_A,
                "hourly_rate": "60.00",
                "material_markup": "0.10",
                "vat_rate": "0.20",
                "vat_treatment": "standard",
                "site_fee": "CONFIRMED_ZERO",
                "active": True,
                "confirmed_at": "2026-12-30T10:00:00Z",
            }]
        if path == "customer_rate_cards":
            return [_rate_row("HINGE_G13", rate="10.00", minutes=15)]
        return []

    monkeypatch.setattr(engine_api, "_supabase_get", _fake_get_ready)
    r2 = client.post(
        "/api/v1/requote",
        headers={"X-Webhook-Secret": "test-secret"},
        json={
            "job_id": "job-2",
            "customer_id": CUST_A,
            "canonical_payload": {
                "doors": saved_doors,
                "rates": {"labour_rate_gbp": "1.00", "material_markup": "0.00", "vat_rate": "0.00", "site_fee_gbp": "0.00"},
                "vat_treatment": "not_vat_registered",
            },
            "adjustments": {"labour_rate_gbp": "2.00"},
        },
    )
    assert r2.status_code == 200
    body = r2.json()
    # Authoritative server rate (£60/hr, £10 hinge, 10% markup, 20% VAT) wins over caller-supplied values.
    assert body["result"]["hourly_rate_gbp"] == "60.00"
    assert body["result"]["material_base_gbp"] == "20.00"
    assert body["result"]["material_total_gbp"] == "22.00"
    assert body["result"]["labour_gbp"] == "30.00"
    assert body["result"]["vat_gbp"] == "10.40"
    assert body["result"]["gross_gbp"] == "62.40"


# ---------------------------------------------------------------------------
# P5-07: No false QUOTE_BLOCKED on all-PASS NO_REMEDIALS_REQUIRED
# ---------------------------------------------------------------------------

def test_p5_07_no_false_quote_blocked_on_all_pass(tmp_path):
    records = [{"door_id": "FD-01", "status": "pass", "findings": "Satisfactory", "page": 1, "rating": "FD30S"}]
    b_info = {
        "_priced_pack": False,
        "job_id": "job-pass",
        "building_name": "Clean Site",
        "jurisdiction": "England & Wales",
        "no_remedials_required": True,
        "hold_no_rate": True,  # Even if caller passed True, X-Ray ignores for NO_REMEDIALS_REQUIRED.
        "release_state": "NO_REMEDIALS_REQUIRED",
        "passed_count": 1,
        "no_access_count": 0,
        "not_inspected_count": 0,
        "all_status_records": records,
    }
    xlsx = tmp_path / "pass.xlsx"
    pdf = tmp_path / "pass.pdf"
    generators.generate_client_tender_schedule(b_info, str(xlsx))
    generators.generate_client_tender_pack_pdf(b_info, str(pdf))
    audit = main.run_track1_client_output_audit(str(xlsx), str(pdf), b_info, [], [], {}, [], 1, 0)
    assert audit["integrity_pass"] is True
    assert audit["quote_blocked"] is False


# ---------------------------------------------------------------------------
# P5-08: Legacy XLSX formula injection hardening
# ---------------------------------------------------------------------------

def test_p5_08_legacy_excel_pack_hardens_formula_injection(tmp_path):
    doors = [{
        "door_id": "=1+1",
        "floor": "+SUM(A1:A2)",
        "rating": "-FD30",
        "defect": "@HYPERLINK(\"http://evil\")",
        "remedial_action": "\t=cmd|' /C calc'!A0",
        "priority": "\n=2+2",
        "labour_mins": 30,
        "materials": [{"part_code": "HINGE", "part_needed": "=IMPORTXML()", "unit": "=UNIT", "qty": 1, "unit_cost_gbp": 10.0}],
    }]
    info = {
        "building_name": "Legacy Test",
        "passed_ids": ["=PASS1"],
        "no_access_ids": ["+NA1"],
        "excluded_doors": [{"door_id": "-EX1", "reason": "@REASON"}],
    }
    out = tmp_path / "legacy.xlsx"
    generators.generate_excel_pack(info, doors, str(out))
    wb = openpyxl.load_workbook(out, data_only=False)
    for cell in (
        wb["Executive_Dashboard"]["C20"],
        wb["Executive_Dashboard"]["C21"],
        wb["Executive_Dashboard"]["C22"],
        wb["Carpenter_Schedule"]["A5"],
        wb["Carpenter_Schedule"]["B5"],
        wb["Carpenter_Schedule"]["C5"],
        wb["Carpenter_Schedule"]["D5"],
        wb["Carpenter_Schedule"]["E5"],
        wb["Carpenter_Schedule"]["F5"],
        wb["Carpenter_Schedule"]["K5"],
        wb["Material_Order_BoM"]["A5"],
        wb["Material_Order_BoM"]["B5"],
        wb["Material_Breakdown"]["A5"],
        wb["Material_Breakdown"]["B5"],
        wb["Material_Breakdown"]["C5"],
    ):
        assert cell.data_type == "s", f"{cell.coordinate} should be string, got {cell.data_type}"
        assert cell.number_format == "@"
        assert cell.quotePrefix is True
    wb.close()


# ---------------------------------------------------------------------------
# P5-09: Fail-closed zero-price ordinary SKU gate
# ---------------------------------------------------------------------------

def test_p5_09_zero_price_ordinary_sku_rejected_unless_authorised():
    rows_unauth = [_rate_row("HINGE_FREE", rate="0.00", minutes=10, allow_zero_rate=False)]
    doors = [{"door_id": "D-01", "materials": [{"part_code": "HINGE_FREE", "qty": 1, "unit": "Each"}]}]
    res = main.apply_customer_rate_cards(doors, rows_unauth, CUST_A)
    assert res["ready"] is False
    assert doors[0]["materials"][0]["is_unmapped"] is True

    rows_auth = [_rate_row("HINGE_FREE", rate="0.00", minutes=10, allow_zero_rate=True)]
    doors2 = [{"door_id": "D-01", "materials": [{"part_code": "HINGE_FREE", "qty": 1, "unit": "Each"}]}]
    res2 = main.apply_customer_rate_cards(doors2, rows_auth, CUST_A)
    assert res2["ready"] is True
    assert doors2[0]["materials"][0]["allow_zero_rate"] is True


# ---------------------------------------------------------------------------
# P4-02: Contractor override full-index collision check
# ---------------------------------------------------------------------------

def test_p4_02_contractor_override_full_index_collision_check():
    rows = [
        _rate_row("SKU_A", description="Alpha Fire Closer", aliases=["alpha-alias"], rate="50.00", minutes=30),
        _rate_row("SKU_B", description="Beta Fire Closer", aliases=["beta-alias"], rate="60.00", minutes=30),
    ]
    # Override attempts to hijack SKU_A's alias to point at SKU_B.
    overrides = [{
        "customer_id": CUST_A,
        "contractor_sku": "alpha-alias",
        "canonical_sku": "SKU_B",
        "status": "active",
    }]
    doors = [{"door_id": "D-OV", "materials": [{"part_code": "alpha-alias", "qty": 1, "unit": "Each"}]}]
    res = main.apply_customer_rate_cards(doors, rows, CUST_A, contractor_sku_overrides=overrides)
    assert res["ready"] is False
    assert doors[0]["materials"][0]["is_unmapped"] is True


# ---------------------------------------------------------------------------
# P4-03: Preserve model & dimension numbers in rate-card tokenizer
# ---------------------------------------------------------------------------

def test_p4_03_tokenizer_preserves_models_and_dimensions():
    assert main._rate_match_tokens("LAS8001si") != main._rate_match_tokens("LAS7001si")
    assert main._rate_match_tokens("EN3-5") != main._rate_match_tokens("EN3-4")
    assert main._rate_match_tokens("300x70mm") != main._rate_match_tokens("400x70mm")
    assert main._rate_match_tokens("15x4mm") != main._rate_match_tokens("20x4mm")
    assert "30m" not in main._rate_match_tokens("30min")


# ---------------------------------------------------------------------------
# P4-04: Clause-level negation / retained-part guard
# ---------------------------------------------------------------------------

def test_p4_04_clause_level_negation_retained_part_guard():
    mixed = "replace overhead closer; retain existing fire hinges"
    assert main._approved_alias_occurs(mixed, "overhead closer") is True
    assert main._approved_alias_occurs(mixed, "fire hinges") is False

    for negated in (
        "existing fire hinges intact",
        "retain existing closer",
        "do not replace smoke seal",
        "smoke seal working ok, no replacement required",
    ):
        assert main._approved_alias_occurs(negated, "fire hinges") is False
        assert main._approved_alias_occurs(negated, "smoke seal") is False

    # Even with qty=1, a fully retained/negated uncoded line must stay UNMAPPED.
    rows = [_rate_row("HINGE_G13", aliases=["fire hinges"], rate="8.00", minutes=10)]
    doors = [{"door_id": "D-NEG", "materials": [{"part_code": "UNMAPPED", "part_needed": "retain existing fire hinges", "qty": 1}]}]
    res = main.apply_customer_rate_cards(doors, rows, CUST_A)
    assert res["ready"] is False
    assert doors[0]["materials"][0]["is_unmapped"] is True


# ---------------------------------------------------------------------------
# P4-10: Scalar vs list normalize_raw_materials unit parity
# ---------------------------------------------------------------------------

def test_p4_10_scalar_vs_list_normalize_raw_materials_unit_parity():
    list_items, _, _ = main.normalize_raw_materials(
        {"materials": [{"part_code": "HINGE_G13", "part_needed": "Hinge", "qty": 2, "unit": "Pair"}]},
        False,
    )
    scalar_items, _, _ = main.normalize_raw_materials(
        {"part_code": "HINGE_G13", "part_needed": "Hinge", "qty": 2, "unit": "Pair"},
        False,
    )
    assert list_items == scalar_items
    assert scalar_items[0]["unit"] == "Pair"


# ---------------------------------------------------------------------------
# P4-11: _missing_required_material_categories with PRODUCTION_AI_ENABLED on/off
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flag", [False, True])
def test_p4_11_missing_required_material_categories_both_flags(monkeypatch, flag):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", flag)
    failed, *_ = main.process_extracted_doors([{
        "door_id": "D-AI",
        "status": "fail",
        "rating": "FD30S",
        "findings": "Closer faulty",
        "required_works": "Replace door closer",
        "materials": [],
        "page": 1,
    }])
    assert len(failed) == 1
    if flag:
        assert any("door closer" in (m.get("custom_description") or "").lower() for m in failed[0]["materials"])


# ---------------------------------------------------------------------------
# P4-12: Consistent REVIEW status in PDF Status Register
# ---------------------------------------------------------------------------

def test_p4_12_pdf_status_register_maps_unknown_to_review(tmp_path):
    pdf = tmp_path / "status_review.pdf"
    info = {
        "job_id": "job-rev",
        "building_name": "Review Site",
        "all_status_records": [{"door_id": "D-UNK", "status": "mystery_state", "findings": "Unclear", "page": 1}],
    }
    generators.generate_prework_pdf(info, [], str(pdf))
    text = " ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages)
    assert "REVIEW" in text
    assert "Status verification / manual review required" in text


# ---------------------------------------------------------------------------
# End-to-End Integration + X-Ray Hardening
# ---------------------------------------------------------------------------

def test_e2e_rate_card_to_xray_and_xray_hardening(tmp_path):
    import hashlib

    doors = [
        {
            "door_id": "FD-01",
            "door_uid": "FD-01",
            "status": "fail",
            "rating": "FD30S",
            "floor": "Ground",
            "findings": "Defective hinges",
            "required_works": "Replace 4 hinges",
            "page": 1,
            "materials": [{"part_code": "HINGE_PK3", "qty": 4, "unit": "Pack"}],
        },
        {
            "door_id": "FD-02",
            "door_uid": "FD-02",
            "status": "fail",
            "rating": "FD30S",
            "floor": "First",
            "findings": "Door sticking",
            "required_works": "Ease and adjust",
            "page": 2,
            "materials": [{"part_code": "LABOUR_EASE_ADJUST", "qty": 1, "unit": "Adjustment"}],
        },
    ]
    rows = [
        _rate_row("HINGE_PK3", description="Grade 13 Hinges (Pack of 3)", unit="Pack", rate="30.00", minutes=10, pack_rule="CEIL_PACK", pack_size=3),
        _rate_row("LABOUR_EASE_ADJUST", description="Ease and adjust door leaf", unit="Adjustment", rate="0.00", minutes=30),
    ]
    applied = main.apply_customer_rate_cards(doors, rows, CUST_A)
    assert applied["ready"] is True

    comm = _commercial(hourly_rate="60.00", material_markup="0.10", vat_rate="0.20", vat_treatment="standard", setup_fee_gbp="CONFIRMED_ZERO")
    quote = main.build_priced_quote(doors, comm)
    assert quote is not None
    assert quote["status"] == "REQUOTE_READY"
    assert main.validate_ready_material_lines_schema(quote) == []

    passed = [{"door_id": "FD-03", "door_uid": "FD-03", "status": "pass", "rating": "FD30S", "floor": "Second", "findings": "OK", "page": 3}]
    b_info = {
        "_priced_pack": True,
        "release_state": "READY",
        "job_id": "fd_e2e_b2",
        "building_name": "Batch 2 Site",
        "client_company": "Client Co",
        "contractor_company": "Contractor Co",
        "jurisdiction": "England & Wales",
        "hourly_rate": "60.00",
        "material_markup": "0.10",
        "setup_fee_gbp": "CONFIRMED_ZERO",
        "site_fee": "CONFIRMED_ZERO",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
        "passed_count": 1,
        "no_access_count": 0,
        "not_inspected_count": 0,
        "all_status_records": doors + passed,
        "quote_totals": quote,
    }
    xlsx = tmp_path / "ready.xlsx"
    pdf = tmp_path / "ready.pdf"
    generators.generate_client_tender_schedule(b_info, str(xlsx))
    b_info["output_xlsx_sha256"] = hashlib.sha256(xlsx.read_bytes()).hexdigest()
    b_info["output_sha256"] = b_info["output_xlsx_sha256"]
    generators.generate_client_tender_pack_pdf(b_info, str(pdf))

    audit = main.run_track1_client_output_audit(str(xlsx), str(pdf), b_info, doors, [], comm, [], 3, 0)
    assert audit["integrity_pass"] is True, audit["review_reasons"]

    # X-Ray hardening: hidden sheet fails.
    wb_h = openpyxl.load_workbook(xlsx)
    wb_h["Remedial_Line_Items"].sheet_state = "hidden"
    xlsx_hidden = tmp_path / "hidden.xlsx"
    wb_h.save(xlsx_hidden)
    wb_h.close()
    audit_h = main.run_track1_client_output_audit(str(xlsx_hidden), str(pdf), b_info, doors, [], comm, [], 3, 0)
    assert audit_h["integrity_pass"] is False
    assert any("hidden worksheet" in r.lower() for r in audit_h["review_reasons"])

    # X-Ray hardening: hidden row fails.
    wb_r = openpyxl.load_workbook(xlsx)
    wb_r["Client_Tender_Schedule"].row_dimensions[2].hidden = True
    xlsx_hrow = tmp_path / "hrow.xlsx"
    wb_r.save(xlsx_hrow)
    wb_r.close()
    audit_r = main.run_track1_client_output_audit(str(xlsx_hrow), str(pdf), b_info, doors, [], comm, [], 3, 0)
    assert audit_r["integrity_pass"] is False
    assert any("hidden row" in r.lower() for r in audit_r["review_reasons"])

    # X-Ray hardening: cached total mismatch fails.
    import zipfile, xml.etree.ElementTree as ET
    # Use missing cached value (openpyxl save strips cached <v>) to verify X-Ray catches it.
    wb_c = openpyxl.load_workbook(xlsx)
    xlsx_nocache = tmp_path / "nocache.xlsx"
    wb_c.save(xlsx_nocache)
    wb_c.close()
    audit_c = main.run_track1_client_output_audit(str(xlsx_nocache), str(pdf), b_info, doors, [], comm, [], 3, 0)
    assert audit_c["integrity_pass"] is False
    assert any("cached" in r.lower() for r in audit_c["review_reasons"])

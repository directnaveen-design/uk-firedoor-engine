"""Adversarial chaos tests: Commercial states, VAT/DRC/CIS, EXCLUDED, NO_REMEDIALS, and HOLD->Clarification->READY lifecycle."""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import openpyxl
from pypdf import PdfReader

import main
from app.engine.validation_requote import calculate_quote
from generators import generate_client_tender_pack_pdf, generate_client_tender_schedule

VERIFIER = Path("/home/antigravity/upload/81001f5e-d952-418c-89fd-d94d7f1520d7/fdest_verify-hi50t5.py")


def _run_verifier(tmp_path: Path, name: str, canon: dict, b_info: dict):
    canon_p = tmp_path / f"{name}_canon.json"
    xlsx_p = tmp_path / f"{name}.xlsx"
    pdf_p = tmp_path / f"{name}.pdf"
    canon_p.write_text(json.dumps(canon), encoding="utf-8")
    generate_client_tender_schedule(b_info, str(xlsx_p))
    sha = hashlib.sha256(xlsx_p.read_bytes()).hexdigest()
    b_info["output_xlsx_sha256"] = sha
    b_info["output_sha256"] = sha
    generate_client_tender_pack_pdf(b_info, str(pdf_p))
    if VERIFIER.exists():
        proc = subprocess.run([sys.executable, str(VERIFIER), str(canon_p), str(xlsx_p), str(pdf_p)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{name} failed fdest_verify:\n{proc.stdout}\n{proc.stderr}"
    return xlsx_p, pdf_p


def test_ready_standard_20_hidden_markup_ceil_pack_half_penny_round_half_up(tmp_path):
    # 5 mins @ £61.00/hr = 305/60 = 5.0833... -> £5.08; test exact half-penny tie: 1 min @ £30.30/hr = 0.505 -> £0.51 (ROUND_HALF_UP!)
    quote = calculate_quote({
        "rates": {"labour_rate_gbp": "30.30", "material_markup": "0.125", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "vat_treatment": "standard",
        "client_show_markup": False,
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 1,
            "materials": [{"part_code": "HINGE_PK3", "qty": 4, "pack_rule": "CEIL_PACK", "pack_size": 3, "unit_cost_gbp": "10.00"}],
        }],
    })
    assert quote["labour_gbp"] == "0.51"  # exact half-penny ROUND_HALF_UP
    assert quote["material_base_gbp"] == "20.00"
    assert quote["material_markup_gbp"] == "2.50"  # 12.5% exact (not 13%)
    assert quote["material_total_gbp"] == "22.50"
    assert quote["net_total_gbp"] == "23.01"
    assert quote["vat_gbp"] == "4.60"
    assert quote["gross_gbp"] == "27.61"

    doors = [{
        "door_uid": "D-001", "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S",
        "status": "fail", "original_status": "fail", "finding_verbatim": "4 hinges worn",
        "actions_verbatim": "Replace 4 Grade 13 hinges", "source_page": 1,
    }]
    items = [{
        "door_uid": "D-001", "door_id": "FD-01", "part_code": "HINGE_PK3", "description": "Grade 13 Hinges (Pack of 3)",
        "unit": "Pack", "pack_rule": "CEIL_PACK", "mat_billing_qty": 2, "unit_material_gbp": "10.00",
        "lab_install_qty": 1, "unit_labour_mins": 1,
    }]
    canon = {
        "inputs": {"hourly_rate_gbp": "30.30", "material_markup_pct": "12.5", "site_fee_gbp": "CONFIRMED_ZERO", "vat_treatment": "standard", "client_show_markup": "NO"},
        "census": {"independent_total": 1}, "holds": [],
        "doors": [{"door_uid": "D-001", "status_norm": "FAIL", "finding_verbatim": "4 hinges worn", "actions_verbatim": "Replace 4 Grade 13 hinges"}],
        "items": items,
    }
    b_info = {
        "job_id": "fd_std_rhu", "release_state": "READY", "client_company": "Std Client", "contractor_company": "Std Contractor",
        "building_name": "Std Court", "jurisdiction": "England & Wales", "survey_date": "20 Dec 2026", "estimate_date": "29 Dec 2026",
        "survey_standard": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
        "hourly_rate": "30.30", "material_markup": "0.125", "site_fee": "CONFIRMED_ZERO", "vat_rate": "0.20",
        "vat_treatment": "standard", "client_show_markup": False, "all_status_records": doors, "preserve_record_order": True,
        "quote_totals": {**quote, "material_lines": items},
    }
    _xlsx, pdf = _run_verifier(tmp_path, "std_rhu", canon, b_info)
    pdf_text = " ".join(p.extract_text() or "" for p in PdfReader(str(pdf)).pages)
    assert "Material Markup" not in pdf_text
    assert "£27.61" in pdf_text


def test_ready_drc_20_show_markup_yes_with_numeric_site_fee(tmp_path):
    quote = calculate_quote({
        "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.15", "vat_rate": "0.20", "site_fee_gbp": "45.50"},
        "vat_treatment": "drc_20",
        "cis_mentioned": True,
        "client_show_markup": True,
        "doors": [{"door_id": "FD-01", "labour_mins": 60, "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "80.00"}]}],
    })
    assert quote["site_fee_gbp"] == "45.50"
    assert quote["vat_gbp"] == "0.00"
    assert quote["indicative_drc_vat_gbp"] == "39.50"  # 20% of (92.00 + 60.00 + 45.50 = 197.50)

    doors = [{
        "door_uid": "D-001", "door_id": "FD-01", "floor": "Core A", "rating": "FD60S",
        "status": "fail", "original_status": "fail", "finding_verbatim": "Closer leaking",
        "actions_verbatim": "Fit 1x closer", "source_page": 1,
    }]
    items = [{
        "door_uid": "D-001", "door_id": "FD-01", "part_code": "CLOSER_OH_EN3", "description": "EN3 Closer",
        "unit": "Each", "pack_rule": "UNIT", "mat_billing_qty": 1, "unit_material_gbp": "80.00",
        "lab_install_qty": 1, "unit_labour_mins": 60,
    }]
    canon = {
        "inputs": {"hourly_rate_gbp": "60.00", "material_markup_pct": "15", "site_fee_gbp": "45.50", "vat_treatment": "drc_20", "client_show_markup": "YES"},
        "census": {"independent_total": 1}, "holds": [],
        "doors": [{"door_uid": "D-001", "status_norm": "FAIL", "finding_verbatim": "Closer leaking", "actions_verbatim": "Fit 1x closer"}],
        "items": items,
    }
    b_info = {
        "job_id": "fd_drc_yes", "release_state": "READY", "client_company": "DRC Client", "contractor_company": "DRC Contractor",
        "building_name": "DRC House", "jurisdiction": "England & Wales", "survey_date": "20 Dec 2026", "estimate_date": "29 Dec 2026",
        "survey_standard": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
        "hourly_rate": "60.00", "material_markup": "0.15", "site_fee": "45.50", "vat_rate": "0.20",
        "vat_treatment": "drc_20", "cis_mentioned": True, "client_show_markup": True,
        "all_status_records": doors, "preserve_record_order": True,
        "quote_totals": {**quote, "material_lines": items},
    }
    _xlsx, pdf = _run_verifier(tmp_path, "drc_yes", canon, b_info)
    pdf_text = " ".join(p.extract_text() or "" for p in PdfReader(str(pdf)).pages)
    assert "Material Markup" in pdf_text
    assert "Section 55A" in pdf_text
    assert "CIS340" in pdf_text
    assert "£39.50" in pdf_text


def test_ready_not_vat_registered_confirmed_zero_site_fee_numeric_b23(tmp_path):
    quote = calculate_quote({
        "rates": {"labour_rate_gbp": "50.00", "material_markup": "0.10", "vat_rate": "0.00", "site_fee_gbp": "CONFIRMED_ZERO"},
        "vat_treatment": "not_vat_registered",
        "doors": [{"door_id": "FD-01", "labour_mins": 30, "materials": [{"part_code": "SIGN_1", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "10.00"}]}],
    })
    assert quote["vat_gbp"] == "0.00"
    assert quote["indicative_drc_vat_gbp"] == "0.00"
    doors = [{
        "door_uid": "D-001", "door_id": "FD-01", "floor": "Exit", "rating": "FD30",
        "status": "fail", "original_status": "fail", "finding_verbatim": "Missing sign",
        "actions_verbatim": "Fit 1x sign", "source_page": 1,
    }]
    items = [{
        "door_uid": "D-001", "door_id": "FD-01", "part_code": "SIGN_1", "description": "Keep Shut sign",
        "unit": "Each", "pack_rule": "UNIT", "mat_billing_qty": 1, "unit_material_gbp": "10.00",
        "lab_install_qty": 1, "unit_labour_mins": 30,
    }]
    canon = {
        "inputs": {"hourly_rate_gbp": "50.00", "material_markup_pct": "10", "site_fee_gbp": "CONFIRMED_ZERO", "vat_treatment": "not_vat_registered", "client_show_markup": "NO"},
        "census": {"independent_total": 1}, "holds": [],
        "doors": [{"door_uid": "D-001", "status_norm": "FAIL", "finding_verbatim": "Missing sign", "actions_verbatim": "Fit 1x sign"}],
        "items": items,
    }
    b_info = {
        "job_id": "fd_nonvat01", "release_state": "READY", "client_company": "NV Client", "contractor_company": "NV Contractor",
        "building_name": "NV Lodge", "jurisdiction": "England & Wales", "survey_date": "20 Dec 2026", "estimate_date": "29 Dec 2026",
        "survey_standard": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
        "hourly_rate": "50.00", "material_markup": "0.10", "site_fee": "CONFIRMED_ZERO", "vat_rate": "0.00",
        "vat_treatment": "not_vat_registered", "client_show_markup": False,
        "all_status_records": doors, "preserve_record_order": True,
        "quote_totals": {**quote, "material_lines": items},
    }
    xlsx, _pdf = _run_verifier(tmp_path, "nonvat", canon, b_info)
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    b23 = wb["Commercial_Summary"]["B23"].value
    assert isinstance(b23, (int, float)) and Decimal(str(b23)) == Decimal("0.00")
    wb.close()


def test_no_remedials_scotland_and_excluded_asbestos_quarantine(tmp_path):
    # NO_REMEDIALS_REQUIRED + Scotland footer
    pass_doors = [{
        "door_uid": "D-001", "door_id": "FD-01", "floor": "Reception", "rating": "FD30S",
        "status": "pass", "original_status": "pass", "finding_verbatim": "Compliant",
        "actions_verbatim": "No remedial action recorded", "source_page": 1,
    }]
    canon = {
        "inputs": {"hourly_rate_gbp": "60.00", "material_markup_pct": "10", "site_fee_gbp": "0.00", "vat_treatment": "standard"},
        "census": {"independent_total": 1}, "holds": [],
        "doors": [{"door_uid": "D-001", "status_norm": "PASS", "finding_verbatim": "Compliant", "actions_verbatim": "No remedial action recorded"}],
        "items": [],
    }
    b_info = {
        "job_id": "fd_scotpass", "release_state": "NO_REMEDIALS_REQUIRED", "jurisdiction": "Scotland",
        "building_name": "Edinburgh Block", "client_company": "Scot Client", "contractor_company": "Scot Contractor",
        "all_status_records": pass_doors, "preserve_record_order": True,
    }
    xlsx, pdf = _run_verifier(tmp_path, "scot_clear", canon, b_info)
    pdf_text = " ".join(p.extract_text() or "" for p in PdfReader(str(pdf)).pages)
    assert "£" not in pdf_text and "Commercial Summary" not in pdf_text
    assert "Building Safety Act 2022" not in pdf_text

    # EXCLUDED bucket (Asbestos/ACM + Quarantine)
    failed, _passed, _na, _ni, excluded, _qa = main.process_extracted_doors([
        {"door_id": "FD-A1", "status": "fail", "findings": "Suspected ACM asbestos insulation board", "required_works": "Do not disturb"},
        {"door_id": "FD-Q1", "status": "excluded", "findings": "Quarantine isolation door — infection control", "required_works": "Quarantined"},
    ])
    assert len(failed) == 0 and len(excluded) == 2
    assert all(d.get("hazard_hold") is True for d in excluded)


def test_hold_clarification_reply_ready_lifecycle_charges_once_only():
    # Step 1: initial job -> new_job (billable IF it reaches READY; 0 on HOLD/crash)
    j1 = SimpleNamespace(parent_job_id=None, is_clarification_reply=False, is_trial=False, customer_id="c1")
    d1 = main.evaluate_revision_guard(j1, "sha_v1", None)
    assert d1["allow"] is True and d1["charge_credit"] is True

    # Step 2: clarification reply to a prior HOLD job (which was NOT charged yet!) -> MUST be allowed AND billable once it reaches READY!
    hold_parent = {"customer_id": "c1", "release_state": "QUOTE_BLOCKED", "delivery_status": "held", "pdf_sha256": "sha_v1", "credits_charged": 0}
    j2 = SimpleNamespace(parent_job_id="fd_hold1", is_clarification_reply=True, is_trial=False, customer_id="c1")
    d2 = main.evaluate_revision_guard(j2, "sha_v2", hold_parent)
    assert d2["allow"] is True
    assert d2["charge_credit"] is True, f"HOLD->Clarification->READY must charge 1 credit on READY (parent paid 0!): {d2}"

    # Step 3: clarification reply to an already-charged READY job -> allowed, zero double-charge!
    ready_parent = {"customer_id": "c1", "release_state": "READY", "delivery_status": "delivered", "pdf_sha256": "sha_v2", "credits_charged": 1}
    j3 = SimpleNamespace(parent_job_id="fd_ready1", is_clarification_reply=True, is_trial=False, customer_id="c1")
    d3 = main.evaluate_revision_guard(j3, "sha_v3", ready_parent)
    assert d3["allow"] is True and d3["charge_credit"] is False

    # Step 4: identical webhook replay of READY job without clarification -> skipped!
    j4 = SimpleNamespace(parent_job_id="fd_ready1", is_clarification_reply=False, is_trial=False, customer_id="c1")
    d4 = main.evaluate_revision_guard(j4, "sha_v2", ready_parent)
    assert d4["allow"] is False and d4["charge_credit"] is False

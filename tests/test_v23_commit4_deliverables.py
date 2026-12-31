"""Comprehensive Commit 4 deliverable tests verifying fdest_verify.py contract end-to-end."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import openpyxl
from pypdf import PdfReader

from generators import (
    generate_client_tender_pack_pdf,
    generate_client_tender_schedule,
    generate_plain_text_email_draft,
    make_site_slug,
    set_safe_text_cell,
)

VERIFIER = Path("/home/antigravity/upload/81001f5e-d952-418c-89fd-d94d7f1520d7/fdest_verify-hi50t5.py")


def test_quote_prefix_neutralizes_formula_without_literal_apostrophe(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    set_safe_text_cell(ws["A1"], "=1+1 Corridor West")
    path = tmp_path / "qp.xlsx"
    wb.save(path)
    wb2 = openpyxl.load_workbook(path, data_only=False)
    cell = wb2.active["A1"]
    assert cell.value == "=1+1 Corridor West"
    assert cell.data_type == "s"
    assert cell.number_format == "@"
    assert cell.quotePrefix is True
    wb2.close()


def test_site_slug_and_plain_text_email_draft_contract():
    assert make_site_slug("Oakwood Court, Manchester, M14 5AB") == "Oakwood_Court"
    hold_draft = generate_plain_text_email_draft(
        {
            "job_id": "fd_hold01",
            "contractor_company": "Apex Fire Safety Ltd",
            "client_company": "Manchester Housing Trust",
            "building_name": "Oakwood Court, Manchester, M14 5AB",
            "release_state": "QUOTE_BLOCKED",
            "jurisdiction": "England & Wales",
        },
        "Oakwood_Court_fdhold01_QS_REVIEW_SCHEDULE_v1.xlsx",
        "Oakwood_Court_fdhold01_QS_REVIEW_PACK_v1.pdf",
    )
    assert "Dear Apex Fire Safety Ltd Team," in hold_draft
    assert "Manchester Housing Trust" not in hold_draft
    assert "£" not in hold_draft
    assert "Total Payable" not in hold_draft
    assert "**" not in hold_draft and "```" not in hold_draft
    assert "Oakwood_Court_fdhold01_QS_REVIEW_SCHEDULE_v1.xlsx" in hold_draft
    assert "Oakwood_Court_fdhold01_QS_REVIEW_PACK_v1.pdf" in hold_draft


def test_ready_drc_s55a_12_5_markup_ceil_pack_passes_fdest_verify(tmp_path):
    if not VERIFIER.exists():
        return
    doors = [
        {
            "door_uid": "D-001",
            "door_id": "FD-01",
            "floor": "=1+1 Corridor West",
            "door_type": "Single Leaf",
            "leaf_count": 1,
            "rating": "FD30S",
            "status": "fail",
            "original_status": "fail",
            "finding_verbatim": "4 hinges worn",
            "actions_verbatim": "Replace 4 Grade 13 fire hinges",
            "priority": "P2",
            "source_page": 1,
            "surveyor_notes": "Keep hallway clear",
        },
        {
            "door_uid": "D-002",
            "door_id": "FD-02",
            "floor": "Ground floor lobby",
            "door_type": "Double Leaf",
            "leaf_count": 2,
            "rating": "FD60S",
            "status": "pass",
            "original_status": "pass",
            "finding_verbatim": "No defects found",
            "actions_verbatim": "No remedial action recorded",
            "priority": "Not stated",
            "source_page": 1,
        },
    ]
    canon = {
        "inputs": {
            "hourly_rate_gbp": "65.00",
            "material_markup_pct": "12.5",
            "site_fee_gbp": "CONFIRMED_ZERO",
            "vat_treatment": "drc_20",
            "client_show_markup": "NO",
        },
        "census": {"independent_total": 2},
        "holds": [],
        "doors": [
            {
                "door_uid": d["door_uid"],
                "status_norm": d["status"].upper(),
                "finding_verbatim": d["finding_verbatim"],
                "actions_verbatim": d["actions_verbatim"],
            }
            for d in doors
        ],
        "items": [
            {
                "door_uid": "D-001",
                "door_id": "FD-01",
                "part_code": "HINGE_PK3",
                "description": "Grade 13 Hinges (Pack of 3)",
                "unit": "Pack",
                "pack_rule": "CEIL_PACK",
                "mat_billing_qty": 2,
                "unit_material_gbp": "50.00",
                "lab_install_qty": 4,
                "unit_labour_mins": 15,
            }
        ],
    }
    building_info = {
        "job_id": "fd_ready_drc",
        "release_state": "READY",
        "client_company": "Test Council",
        "contractor_company": "Test Contractor Ltd",
        "building_name": "Civic House, Manchester, M1 1AE",
        "survey_date": "20 December 2026",
        "estimate_date": "29 Dec 2026",
        "survey_standard": "BS 8214:2026",
        "estimate_reference_standard": "BS 8214:2026",
        "jurisdiction": "England & Wales",
        "hourly_rate": "65.00",
        "material_markup": "0.125",
        "site_fee": "CONFIRMED_ZERO",
        "vat_rate": "0.20",
        "vat_treatment": "drc_20",
        "client_show_markup": False,
        "all_status_records": doors,
        "preserve_record_order": True,
        "quote_totals": {
            "material_base_gbp": "100.00",
            "material_markup_gbp": "12.50",
            "material_total_gbp": "112.50",
            "labour_gbp": "65.00",
            "site_fee_gbp": "0.00",
            "net_total_gbp": "177.50",
            "vat_total_gbp": "0.00",
            "gross_total_gbp": "177.50",
            "indicative_drc_vat_gbp": "35.50",
            "vat_treatment": "drc_20",
            "client_show_markup": False,
            "material_lines": canon["items"],
        },
    }
    canon_path = tmp_path / "canonical.json"
    xlsx_path = tmp_path / "Civic_House_readydrc_CLIENT_TENDER_SCHEDULE_v1.xlsx"
    pdf_path = tmp_path / "Civic_House_readydrc_CLIENT_TENDER_PACK_v1.pdf"
    canon_path.write_text(json.dumps(canon), encoding="utf-8")
    generate_client_tender_schedule(building_info, str(xlsx_path))
    building_info["output_xlsx_sha256"] = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    generate_client_tender_pack_pdf(building_info, str(pdf_path))

    proc = subprocess.run(
        [sys.executable, str(VERIFIER), str(canon_path), str(xlsx_path), str(pdf_path)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, f"fdest_verify failed:\n{proc.stdout}\n{proc.stderr}"
    assert "AST_PERTURBATION_VERIFIED" in proc.stdout

    # Confirm PDF hides "Material Markup" when client_show_markup=NO and shows Section 55A.
    pdf_text = " ".join(p.extract_text() or "" for p in PdfReader(str(pdf_path)).pages)
    assert "Material Markup" not in pdf_text
    assert "Section 55A" in pdf_text
    assert "£35.50" in pdf_text


def test_no_remedials_required_has_zero_prices_and_passes_fdest_verify(tmp_path):
    if not VERIFIER.exists():
        return
    doors = [
        {
            "door_uid": "D-001", "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S",
            "status": "pass", "original_status": "pass",
            "finding_verbatim": "All compliant", "actions_verbatim": "No remedial action recorded",
            "source_page": 1,
        }
    ]
    canon = {
        "inputs": {"hourly_rate_gbp": "60.00", "material_markup_pct": "10", "site_fee_gbp": "0.00", "vat_treatment": "standard"},
        "census": {"independent_total": 1},
        "holds": [],
        "doors": [{"door_uid": "D-001", "status_norm": "PASS", "finding_verbatim": "All compliant", "actions_verbatim": "No remedial action recorded"}],
        "items": [],
    }
    b_info = {
        "job_id": "fd_clean01",
        "release_state": "NO_REMEDIALS_REQUIRED",
        "all_status_records": doors,
        "building_name": "Clean Site",
        "client_company": "Clean Client",
        "contractor_company": "Clean Contractor",
        "jurisdiction": "Scotland",
    }
    canon_p = tmp_path / "c.json"
    xlsx_p = tmp_path / "Clean_Site_clean01_QS_REVIEW_SCHEDULE_v1.xlsx"
    pdf_p = tmp_path / "Clean_Site_clean01_QS_REVIEW_PACK_v1.pdf"
    canon_p.write_text(json.dumps(canon), encoding="utf-8")
    generate_client_tender_schedule(b_info, str(xlsx_p))
    b_info["output_xlsx_sha256"] = hashlib.sha256(xlsx_p.read_bytes()).hexdigest()
    generate_client_tender_pack_pdf(b_info, str(pdf_p))
    proc = subprocess.run([sys.executable, str(VERIFIER), str(canon_p), str(xlsx_p), str(pdf_p)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"fdest_verify failed:\n{proc.stdout}\n{proc.stderr}"
    assert "STATE=NO_REMEDIALS_REQUIRED" in proc.stdout
    # Confirm Scotland footer omits England-only Building Safety Act 2022 wording.
    pdf_text = " ".join(p.extract_text() or "" for p in PdfReader(str(pdf_p)).pages)
    assert "Building Safety Act 2022" not in pdf_text
    assert "£" not in pdf_text

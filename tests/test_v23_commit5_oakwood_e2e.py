"""End-to-end Oakwood Court v2.3 regression gate (zero PII, exact metadata, fdest_verify.py exit 0)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pdfplumber
from pypdf import PdfReader

import main
from app.engine.deterministic_parser import parse_pdf_bytes
from generators import (
    generate_client_tender_pack_pdf,
    generate_client_tender_schedule,
    generate_plain_text_email_draft,
    make_short_ref,
    make_site_slug,
    natural_door_id_sort_key,
)

OAKWOOD_PDF = Path(
    "/home/antigravity/upload/384e28da-f34e-4117-95b0-207571426c9b/"
    "Oakwood_Court_Fire_Door_Inspection_Report_(Synthetic_Test)-cizn1d.pdf"
)
VERIFIER = Path(
    "/home/antigravity/upload/81001f5e-d952-418c-89fd-d94d7f1520d7/fdest_verify-hi50t5.py"
)


def test_oakwood_v23_e2e_redacts_pii_keeps_technical_and_passes_fdest_verify(tmp_path):
    if not OAKWOOD_PDF.exists() or not VERIFIER.exists():
        return
    parsed = parse_pdf_bytes(OAKWOOD_PDF.read_bytes())
    assert parsed["end_client_name"] == "Manchester Housing Trust (Council End-User)"
    assert parsed["contractor_company"] == "Apex Fire Safety Ltd (Synthetic)"
    assert parsed["site_name"] == "Oakwood Court, Manchester, M14 5AB"
    assert parsed["survey_date"] == "20 December 2026"
    assert parsed["survey_standard"] == "BS 8214:2026"
    assert parsed["census"]["independent_total"] == 19

    failed, passed, no_access, not_inspected, excluded, qa = main.process_extracted_doors(parsed["doors"])
    assert len(failed) == 16 and len(passed) == 2 and len(no_access) == 1
    assert not [w for w in qa if "malformed material entry" in w.lower()]
    assert any("FD-01" in w and "duplicate" in w.lower() for w in qa)

    records = failed + passed + no_access + not_inspected + excluded
    records.sort(key=lambda r: (int(r.get("source_page") or r.get("page") or 0), natural_door_id_sort_key(r.get("door_id"))))
    for r in records:
        r.setdefault("door_uid", r["door_id"])

    job_id = "fd_oakwoodv23"
    reasons = list(dict.fromkeys((parsed.get("_review_reasons") or []) + qa + [
        "No approved customer rate profile supplied; commercial output remains on hold.",
    ]))
    b_info = {
        "job_id": job_id,
        "release_state": "QUOTE_BLOCKED",
        "hold_no_rate": True,
        "needs_review": True,
        "contractor_company": parsed["contractor_company"],
        "client_company": parsed["end_client_name"],
        "building_name": parsed["site_name"],
        "jurisdiction": parsed["jurisdiction"],
        "survey_date": parsed["survey_date"],
        "estimate_date": "29 Dec 2026",
        "survey_standard": parsed["survey_standard"],
        "estimate_reference_standard": parsed["survey_standard"],
        "all_status_records": records,
        "preserve_record_order": True,
        "passed_count": len(passed),
        "no_access_count": len(no_access),
        "not_inspected_count": len(not_inspected),
        "excluded_count": len(excluded),
        "review_reasons": reasons,
        "processing_warnings": qa,
    }
    slug = make_site_slug(parsed["site_name"])
    ref = make_short_ref(job_id)
    assert ref == "oakwoodv23"
    xlsx = tmp_path / f"{slug}_{ref}_QS_REVIEW_SCHEDULE_v1.xlsx"
    pdf = tmp_path / f"{slug}_{ref}_QS_REVIEW_PACK_v1.pdf"
    canon_p = tmp_path / "canonical.json"

    generate_client_tender_schedule(b_info, str(xlsx))
    sha = hashlib.sha256(xlsx.read_bytes()).hexdigest()
    b_info["output_xlsx_sha256"] = sha
    b_info["output_sha256"] = sha
    generate_client_tender_pack_pdf(b_info, str(pdf))

    canon = {
        "inputs": {"hourly_rate_gbp": "0.00", "material_markup_pct": "0", "site_fee_gbp": "0.00", "vat_treatment": "standard"},
        "census": parsed["census"],
        "holds": reasons,
        "doors": [
            {
                "door_uid": r["door_uid"],
                "status_norm": {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS", "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}[str(r["status"]).lower()],
                "finding_verbatim": r["finding_verbatim"],
                "actions_verbatim": r["actions_verbatim"],
            }
            for r in records
        ],
        "items": [],
    }
    canon_p.write_text(json.dumps(canon), encoding="utf-8")

    # 1. Verify fdest_verify.py exits 0
    proc = subprocess.run([sys.executable, str(VERIFIER), str(canon_p), str(xlsx), str(pdf)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    # 2. Verify zero PII / Art. 9 health leaks in XLSX & PDF while technical notes remain
    pdf_text = " ".join(" ".join(p.extract_text() or "" for p in PdfReader(str(pdf)).pages).split())
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    xlsx_text = " ".join(str(c.value or "") for ws in wb.worksheets for row in ws.iter_rows() for c in row)
    for forbidden in ("Sarah Jenkins", "07700 900456", "dementia", "wheelchair", "900111"):
        assert forbidden.lower() not in pdf_text.lower(), f"PII leak in PDF: {forbidden}"
        assert forbidden.lower() not in xlsx_text.lower(), f"PII leak in XLSX: {forbidden}"
    for technical in ("11mm bottom gap", "EN 1634-1", "plug-and-redrill", "EN 1154 Power 3-5", "Double Leaf"):
        assert technical in pdf_text, f"Missing technical note in PDF: {technical}"
    # Formula neutralization without literal apostrophe
    fd06_cell = [wb["Client_Tender_Schedule"].cell(r, 3) for r in range(2, 21) if wb["Client_Tender_Schedule"].cell(r, 2).value == "FD-06"][0]
    assert fd06_cell.value == "=1+1 Corridor West"
    assert fd06_cell.quotePrefix is True
    # JOB-LEVEL rows deduplicated well below old 20 duplicates
    job_rows = [r for r in wb["QS_Unpriced_Actions"].iter_rows(min_row=2, values_only=True) if r[1] == "JOB-LEVEL"]
    assert len(job_rows) <= 6
    wb.close()

    # 3. Verify >= 12mm bottom margin & DejaVuSans font on every page
    with pdfplumber.open(pdf) as pdoc:
        for pg in pdoc.pages:
            margin_mm = (pg.height - max(c["bottom"] for c in pg.chars)) * 25.4 / 72.0
            assert margin_mm >= 12.0, f"Bottom margin clipped: {margin_mm:.2f}mm"
            assert any("DejaVuSans" in c.get("fontname", "") for c in pg.chars)

    # 4. Verify contractor-facing plain-text email draft
    draft = generate_plain_text_email_draft(b_info, xlsx.name, pdf.name)
    assert "Apex Fire Safety Ltd" in draft and "Manchester Housing Trust" not in draft
    assert "£" not in draft and "**" not in draft

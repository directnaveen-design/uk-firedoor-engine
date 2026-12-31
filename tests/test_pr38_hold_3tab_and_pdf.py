from __future__ import annotations

import re

import openpyxl
from pypdf import PdfReader

import main
from generators import (
    generate_client_tender_pack_pdf,
    generate_client_tender_schedule,
    safe_excel_text,
    safe_plain_text,
)


SHEETS = ["QS_Review_Summary", "Client_Tender_Schedule", "QS_Unpriced_Actions"]


def _record(door_id, status="fail", **overrides):
    record = {
        "door_id": door_id,
        "floor": "Ground floor - Corridor West",
        "rating": "FD30S",
        "status": status,
        "findings": "Closer defective" if status == "fail" else "No defects found",
        "remedial_action": "Replace closer" if status == "fail" else "",
        "priority": "P2" if status == "fail" else "Not stated",
        "source_page": 1,
    }
    record.update(overrides)
    return record


def _build(tmp_path, records, *, extra=None):
    info = {
        "job_id": "PR38-SYNTHETIC",
        "building_name": "Synthetic Site",
        "client_company": "Synthetic Client Ltd",
        "estimate_date": "29 Dec 2026",
        "survey_date": "29 Dec 2026",
        "release_state": "HOLD",
        "estimate_reference_standard": "BS 8214:2016",
        "all_status_records": records,
        "passed_count": sum(r.get("status") == "pass" for r in records),
        "no_access_count": sum(r.get("status") == "no_access" for r in records),
        "not_inspected_count": sum(r.get("status") == "not_inspected" for r in records),
        "excluded_count": sum(r.get("status") == "excluded" for r in records),
        "hold_no_rate": True,
        "needs_review": True,
        "review_reasons": ["Synthetic test hold; customer rates not supplied."],
    }
    if extra:
        info.update(extra)
    xlsx = tmp_path / "hold.xlsx"
    pdf = tmp_path / "hold.pdf"
    generate_client_tender_schedule(info, str(xlsx))
    info["output_sha256"] = "synthetic-test-hash"
    generate_client_tender_pack_pdf(info, str(pdf))
    failed = [r for r in records if r.get("status") == "fail"]
    excluded = [r for r in records if r.get("status") == "excluded"]
    return info, xlsx, pdf, failed, excluded


def _audit(xlsx, pdf, info, failed, excluded):
    return main.run_track1_client_output_audit(
        str(xlsx), str(pdf), info, failed, excluded, {}, [], 1, 0
    )


def _sheet_values(workbook):
    return [
        str(cell.value or "")
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
    ]


def test_hold_workbook_has_exact_three_tabs_zero_formulas_and_no_currency(tmp_path):
    records = [
        _record("FD-09", is_unmapped=True, materials=[{"part_needed": "UNMAPPED seal", "qty": None, "is_unmapped": True}]),
        _record("FD-10", rating=""),
        _record("FD-11", quantity_unresolved=True),
        _record("FD-12", remedial_action="Bespoke complete doorset replacement required"),
        _record("FD-13", status="fail", rating="FD30S", materials=[{"part_needed": "Approved closer", "qty": 1}]),
        _record("FD-15", status="pass", findings="Closer failed to latch; recorded as PASS", pass_defect_contradiction=True),
    ]
    info, xlsx, pdf, failed, excluded = _build(tmp_path, records)
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    assert wb.sheetnames == SHEETS
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert not any("£" in value for value in _sheet_values(wb))
    action_text = " ".join(str(cell.value or "") for row in wb["QS_Unpriced_Actions"].iter_rows() for cell in row)
    for door_id in ("FD-09", "FD-10", "FD-11", "FD-12", "FD-15"):
        assert door_id in action_text
    wb.close()
    audit = _audit(xlsx, pdf, info, failed, excluded)
    assert audit["integrity_pass"] is True, audit["details"]


def test_zero_fail_all_pass_has_explicit_action_placeholder_and_passes_xray(tmp_path):
    records = [_record("FD-1", "pass"), _record("FD-2", "pass")]
    info, xlsx, pdf, failed, excluded = _build(
        tmp_path, records,
        extra={"needs_review": False, "hold_no_rate": False, "review_reasons": [],
               "hold_reasons": [], "processing_warnings": []},
    )
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    assert wb.sheetnames == SHEETS
    actions = wb["QS_Unpriced_Actions"]
    action_rows = list(actions.iter_rows(min_row=2, values_only=True))
    assert action_rows == [("—", "—", "CLEAR", "—", "No unpriced remedial actions required", "—")]
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert not any("£" in str(cell.value or "") for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    wb.close()
    audit = _audit(xlsx, pdf, info, failed, excluded)
    assert audit["integrity_pass"] is True, audit["details"]


def test_job_level_reasons_are_carried_to_actions_without_false_clean_placeholder(tmp_path):
    records = [_record("FD-1", "pass", findings="No defects found")]
    info, xlsx, pdf, failed, excluded = _build(
        tmp_path, records,
        extra={
            "needs_review": False, "hold_no_rate": False,
            "review_reasons": ["Manual source reconciliation required."],
            "hold_reasons": ["Customer specification confirmation is outstanding."],
            "processing_warnings": ["Source page classification requires QS review; indicative cost £1,234.50 must be independently verified."],
        },
    )
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    actions = list(wb["QS_Unpriced_Actions"].iter_rows(min_row=2, values_only=True))
    job_rows = [row for row in actions if row[1] == "JOB-LEVEL"]
    assert len(job_rows) == 3
    joined = " ".join(str(row[4]) for row in job_rows)
    for expected in ("Manual source reconciliation", "Customer specification confirmation",
                     "Source page classification"):
        assert expected in joined
    assert "£" not in joined
    assert "1,234.50" not in joined
    assert "No unpriced remedial actions required" not in joined
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert not any("£" in str(cell.value or "") for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    wb.close()


def test_all_non_pass_statuses_receive_qs_triage_rows_and_existing_defects_remain(tmp_path):
    records = [
        _record("FD-09", is_unmapped=True, materials=[{"part_needed": "UNMAPPED seal", "qty": None, "is_unmapped": True}]),
        _record("FD-10", rating=""),
        _record("FD-11", quantity_unresolved=True),
        _record("FD-12", remedial_action="Bespoke complete doorset replacement required"),
        _record("FD-13", status="fail", rating="FD30S", materials=[{"part_needed": "Approved closer", "qty": 1}]),
        _record("FD-15", status="pass", findings="Closer failed to latch; recorded as PASS", pass_defect_contradiction=True),
        _record("FD-20", status="excluded"),
        _record("FD-21", status="no_access"),
        _record("FD-22", status="not_inspected"),
    ]
    info, xlsx, _pdf, _failed, _excluded = _build(tmp_path, records, extra={
        "review_reasons": [], "hold_reasons": [], "processing_warnings": [],
    })
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    actions = list(wb["QS_Unpriced_Actions"].iter_rows(min_row=2, values_only=True))
    by_door = {}
    for row in actions:
        by_door.setdefault(row[1], []).append(str(row[4]))
    for door_id in ("FD-09", "FD-10", "FD-11", "FD-12", "FD-13", "FD-15", "FD-20", "FD-21", "FD-22"):
        assert door_id in by_door
    assert any("exclusion" in value.lower() for value in by_door["FD-20"])
    assert any("re-attendance" in value.lower() or "access" in value.lower() for value in by_door["FD-21"])
    assert any("not inspected" in value.lower() or "inspection" in value.lower() for value in by_door["FD-22"])
    assert not any(cell.data_type == "f" for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    assert not any("£" in str(cell.value or "") for ws in wb.worksheets for row in ws.iter_rows() for cell in row)
    wb.close()
    audit = _audit(xlsx, _pdf, info, _failed, _excluded)
    assert audit["integrity_pass"] is True, audit["details"]


def test_natural_door_id_order_is_identical_in_xlsx_and_pdf(tmp_path):
    ids = ["FD-19", "FD-10", "fd-08", "FD-2", "FD-1"]
    records = [_record(door_id, findings="Synthetic defect") for door_id in ids]
    _info, xlsx, pdf, _failed, _excluded = _build(tmp_path, records)
    wb = openpyxl.load_workbook(xlsx, data_only=True)
    xlsx_ids = [
        str(row[0])
        for row in wb["Client_Tender_Schedule"].iter_rows(min_row=2, min_col=2, max_col=2, values_only=True)
        if row[0] and re.fullmatch("(?i)FD-[0-9]+", str(row[0]))
    ]
    wb.close()
    expected = ["FD-1", "FD-2", "fd-08", "FD-10", "FD-19"]
    assert [x.casefold() for x in xlsx_ids] == [x.casefold() for x in expected]
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages).split())
    # Deduplicate Open Hold Register echoes by checking text after "Client Tender Schedule" section heading.
    sched_text = pdf_text.split("Client Tender Schedule", 1)[-1]
    pdf_ids = [m.group(0) for m in re.finditer(r"(?i)\bFD-(?:1|2|08|10|19)\b", sched_text)]
    assert [x.casefold() for x in pdf_ids] == [x.casefold() for x in expected]


def test_excel_escape_apostrophe_is_hidden_only_on_pdf_plain_text_path(tmp_path):
    raw_equal = "=1+1 Corridor West"
    raw_escaped = "'=1+1 Corridor West"
    records = [
        _record("FD-06", floor=raw_equal),
        _record("FD-07", floor=raw_escaped),
    ]
    _info, xlsx, pdf, _failed, _excluded = _build(tmp_path, records)
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    loc_cells = [wb["Client_Tender_Schedule"].cell(row, 3) for row in (2, 3)]
    assert [c.value for c in loc_cells] == [raw_equal, raw_escaped]
    assert loc_cells[0].quotePrefix is True and loc_cells[0].data_type == "s"
    assert loc_cells[1].data_type == "s" and loc_cells[1].number_format == "@"
    wb.close()
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages).split())
    assert "'=1+1 Corridor West" not in pdf_text
    assert pdf_text.count("=1+1 Corridor West") == 2
    assert safe_plain_text("'ordinary English") == "'ordinary English"


def test_long_finding_generates_pdf_without_reportlab_crash(tmp_path):
    long_finding = "Long finding requiring QS review. " * 450
    records = [_record("FD-16", findings=long_finding)]
    _info, _xlsx, pdf, _failed, _excluded = _build(tmp_path, records)
    reader = PdfReader(str(pdf))
    assert len(reader.pages) >= 1
    assert "FD-16" in " ".join(page.extract_text() or "" for page in reader.pages)


def test_static_hold_xray_fails_closed_on_currency_leak_and_missing_tab(tmp_path):
    records = [_record("FD-09", is_unmapped=True)]
    info, xlsx, pdf, failed, excluded = _build(tmp_path, records)
    wb = openpyxl.load_workbook(xlsx)
    wb["QS_Review_Summary"]["B2"] = "£99.00 must never appear in HOLD"
    wb.save(xlsx)
    result = _audit(xlsx, pdf, info, failed, excluded)
    assert result["integrity_pass"] is False
    assert any("currency symbol" in item.lower() for item in result["review_reasons"])

    # Rebuild cleanly, then remove a mandatory tab to verify the other fail-closed gate.
    info, xlsx, pdf, failed, excluded = _build(tmp_path, records)
    wb = openpyxl.load_workbook(xlsx)
    del wb["QS_Unpriced_Actions"]
    wb.save(xlsx)
    result = _audit(xlsx, pdf, info, failed, excluded)
    assert result["integrity_pass"] is False
    assert any("missing required tab" in item.lower() for item in result["review_reasons"])

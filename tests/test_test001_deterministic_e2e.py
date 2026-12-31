"""Track 1 no-paid-API parser regressions based on TEST-001's table geometry."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import openpyxl
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.engine.deterministic_parser import parse_csv_bytes, parse_pdf_bytes, parse_xlsx_bytes
import main
import hashlib
from pypdf import PdfReader
from generators import STAGE1_BOUNDARY_TEXT, generate_client_tender_schedule, generate_client_tender_pack_pdf

ROOT = Path(__file__).resolve().parent
EXPECTED = json.loads((ROOT / "golden_fixtures" / "test001_expected.json").read_text(encoding="utf-8"))


def _test001_pdf() -> bytes:
    """Create a digital test schedule, including diagonal watermark and right-edge overflow."""
    stream = io.BytesIO()
    c = canvas.Canvas(stream, pagesize=A4, pageCompression=0)
    _width, height = A4
    c.setFont("Helvetica", 9)
    c.drawString(45, height - 55, "Project: Riverside Office Refurbishment")
    c.drawString(45, height - 70, "Site: 25 Example Street, Birmingham, B1 1AA")
    c.drawString(45, height - 85, "Client: Example Fire Door Services Ltd")
    c.drawString(45, height - 100, "Survey date: 15 December 2026")
    c.drawString(45, height - 115, "Total door records: 10")
    c.drawString(45, height - 155, "Door schedule")
    c.drawString(43, height - 178, "Door ID")
    c.drawString(86, height - 178, "Location")
    c.drawString(182, height - 178, "Rating")
    c.drawString(233, height - 178, "Status")
    c.drawString(298, height - 178, "Recorded observation / notes")
    rows = [
        ("D001", "Ground floor – Reception", "FD30S", "FAIL", "Door closer recorded as defective; door does not reliably self-close. No closer model supplied."),
        ("D002", "Ground floor – Corridor A", "FD30S", "FAIL", "Intumescent/smoke seal visibly damaged along hinge edge. Exact seal specification not recorded."),
        ("D003", "Ground floor – Store", "FD60S", "PASS", "Survey record states PASS. No remedial defect recorded."),
        ("D004", "First floor – Office 1", "FD30S", "NO ACCESS", "Room unavailable during survey. No inspection observations recorded."),
        ("D005", "First floor – Stair lobby", "FD60S", "FAIL", "Three hinges recorded; one hinge fixing reported loose. Hinge specification not supplied."),
        ("D006", "First floor – Office 2", "FD30S", "NOT INSPECTED", "Surveyor note: inspection not undertaken. No defect information available."),
        ("D007", "Second floor – Corridor", "FD30S", "FAIL", "Door leaf edge recorded as damaged. Extent and repairability not assessed."),
        ("D008", "Second floor – Plant room", "FD60S", "FAIL", "Door threshold gap measured at 9 mm in survey notes. No floor finish or threshold detail supplied."),
        ("D009", "Second floor – Meeting room", "FD30S", "PASS", "Survey record states PASS. No remedial defect recorded."),
        ("D010", "Basement – Electrical room", "FD60S", "FAIL", "Survey note: possible asbestos-containing material adjacent to frame; not tested or confirmed. Stop and refer for competent assessment before disturbance."),
    ]
    c.setFont("Helvetica", 6.5)
    for i, (door, location, rating, status, note) in enumerate(rows):
        y = height - (195 + i * 17)
        c.drawString(43, y, door)
        c.drawString(86, y, location)
        c.drawString(182, y, rating)
        c.drawString(233, y, status)
        c.drawString(298, y, note)
    c.saveState()
    c.translate(238, height - 300)
    c.rotate(35)
    c.setFont("Helvetica-Bold", 28)
    c.setFillAlpha(0.12)
    c.drawString(0, 0, "TEST ONLY")
    c.restoreState()
    c.drawString(45, height - 430, "Additional information supplied")
    c.drawString(45, height - 450, "No labour rates, SKU catalogue, dimensions, VAT instruction or approval supplied.")
    c.save()
    return stream.getvalue()


def test_test001_pdf_parses_ten_records_and_all_five_statuses_without_watermark_or_clipping():
    result = parse_pdf_bytes(_test001_pdf())
    by_id = {item["door_id"]: item for item in result["doors"]}
    assert len(by_id) == 10
    assert result["site_name"] == EXPECTED["survey"]["site_name"]
    assert result["site_address"] == EXPECTED["survey"]["site_address"]
    assert result["end_client_name"] == EXPECTED["survey"]["client"]
    assert result["total_doors_declared"] == 10
    for expected in EXPECTED["doors"]:
        actual = by_id[expected["door_id"]]
        assert actual["floor"] == expected["location"]
        assert actual["rating"] == expected["rating"]
        assert actual["status"] == expected["status"]
        assert not actual["priority_text"]
        assert actual["est_time_minutes"] is None
        assert actual["materials"] == []
    assert by_id["D006"]["status"] == "not_inspected"
    assert "disturbance" in by_id["D010"]["findings"]
    assert "TEST ONLY" not in by_id["D007"]["rating"] + by_id["D007"]["status"]
    assert "STOP AND REFER" in by_id["D010"]["findings"].upper()


def test_tier_a_csv_preserves_status_and_full_location_without_invented_materials():
    raw = ("Door ID,Floor,Room,Rating,Status,Observation\n"
           "D006,First floor,Office 2,FD30S,NOT INSPECTED,Inspection not undertaken\n"
           "D003,Ground floor,Store,FD60S,PASS,No defect\n").encode()
    result = parse_csv_bytes(raw)
    assert result["doors"][0]["floor"] == "First floor"
    assert result["doors"][0]["room"] == "Office 2"
    assert result["doors"][0]["location"] == "First floor - Office 2"
    assert result["doors"][0]["status"] == "not_inspected"
    assert result["doors"][1]["status"] == "pass"
    assert all(not door["materials"] for door in result["doors"])


def test_tier_a_xlsx_preserves_location_and_does_not_assume_status_or_materials():
    stream = io.BytesIO()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Door ID", "Location", "Rating", "Status", "Recorded observation"])
    ws.append(["D006", "First floor – Office 2", "FD30S", "NOT INSPECTED", "Inspection not undertaken"])
    ws.append(["D003", "Ground floor – Store", "FD60S", "PASS", "No defect"])
    wb.save(stream)
    result = parse_xlsx_bytes(stream.getvalue())
    assert result["doors"][0]["floor"] == "First floor – Office 2"
    assert result["doors"][0]["status"] == "not_inspected"
    assert all(not door["materials"] for door in result["doors"])


def test_parser_never_fabricates_commercial_or_product_fields():
    result = parse_pdf_bytes(_test001_pdf())
    for door in result["doors"]:
        assert door["materials"] == []
        assert door["est_time_minutes"] is None
        assert door["priority_text"] is None
        assert door["client_supplied"] is False


def test_test001_track1_engine_keeps_five_states_and_blocks_all_unmapped_commercial_lines(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    parsed = parse_pdf_bytes(_test001_pdf())
    failed, passed, no_access, not_inspected, excluded, _warnings = main.process_extracted_doors(parsed["doors"])

    assert {d["door_id"] for d in passed} == {"D003", "D009"}
    assert {d["door_id"] for d in no_access} == {"D004"}
    assert {d["door_id"] for d in not_inspected} == {"D006"}
    assert {d["door_id"] for d in excluded} == {"D010"}
    assert {d["door_id"] for d in failed} == {"D001", "D002", "D005", "D007", "D008"}

    by_id = {d["door_id"]: d for d in failed}
    for door_id, door in by_id.items():
        assert door["priority"] == "Not stated"
        assert door["labour_mins"] is None
        assert door["inferred_labour_mins"] is None
        assert door["is_unmapped"] is True
        assert door["materials"][0]["part_code"] == "UNMAPPED"
        assert door["materials"][0]["part_needed"] == "UNMAPPED — spec required"
        assert door["materials"][0]["qty"] is None
        assert door["materials"][0]["unit_cost_gbp"] is None
        assert door["materials"][0]["line_total_gbp"] is None
    assert all("drop seal" not in m["part_needed"].lower() and "hinge" not in m["part_needed"].lower()
               for m in by_id["D002"]["materials"])
    assert all("lipping" not in m["part_needed"].lower()
               for m in by_id["D007"]["materials"])
    assert "possible asbestos-containing material" in excluded[0]["reason"].lower()
    assert "do not disturb" not in " ".join(d["remedial_action"] for d in failed).lower()
    assert main.ProcessJobRequest(job_id="fd_test001").hourly_rate is None
    assert main.ProcessJobRequest(job_id="fd_test001").material_markup is None
    assert main.ProcessJobRequest(job_id="fd_test001").vat_rate is None


def test_test001_client_deliverables_are_static_white_label_and_preserve_all_statuses(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    parsed = parse_pdf_bytes(_test001_pdf())
    failed, passed, no_access, not_inspected, excluded, _warnings = main.process_extracted_doors(parsed["doors"])
    all_records = failed + passed + no_access + not_inspected + excluded
    building = {
        "job_id": "TEST-001",
        "estimate_date": "20 Dec 2026",
        "building_name": parsed["site_name"],
        "client_company": parsed["end_client_name"],
        "estimate_reference_standard": parsed.get("survey_standard") or "Not stated",
        "all_status_records": all_records,
        "passed_count": len(passed),
        "no_access_count": len(no_access),
        "not_inspected_count": len(not_inspected),
        "excluded_count": len(excluded),
        "hold_no_rate": True,
    }
    xlsx = tmp_path / "TEST-001_CLIENT_TENDER_SCHEDULE_v1.xlsx"
    pdf = tmp_path / "TEST-001_CLIENT_TENDER_PACK_v1.pdf"
    generate_client_tender_schedule(building, str(xlsx))
    building["output_sha256"] = hashlib.sha256(xlsx.read_bytes()).hexdigest()
    generate_client_tender_pack_pdf(building, str(pdf))

    wb = openpyxl.load_workbook(xlsx, data_only=False)
    ws = wb["Client_Tender_Schedule"]
    assert all(cell.data_type != "f" for row in ws.iter_rows() for cell in row)
    assert all(cell.hyperlink is None for row in ws.iter_rows() for cell in row)
    text_values = [str(cell.value or "") for ws_i in wb.worksheets for row in ws_i.iter_rows() for cell in row]
    assert STAGE1_BOUNDARY_TEXT in text_values
    assert "Indicative remedial action (for QS review)" in text_values
    for expected_status in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED"):
        assert expected_status in text_values
    assert "D006" in text_values
    assert "UNMAPPED — spec required" in text_values
    assert not any("Unit Cost" in value or "Material Margin" in value for value in text_values)
    wb.close()

    reader = PdfReader(str(pdf))
    pdf_text = " ".join(" ".join(page.extract_text() or "" for page in reader.pages).split())
    assert STAGE1_BOUNDARY_TEXT in pdf_text
    assert "Indicative remedial action (for QS review)" in pdf_text
    assert "NOT INSPECTED" in pdf_text and "NO ACCESS" in pdf_text and "EXCLUDED" in pdf_text
    assert "UNMAPPED — spec required" in pdf_text
    assert "profile_confirmed" not in pdf_text
    assert "est_time_minutes" not in pdf_text
    assert "priority_text" not in pdf_text
    assert "https://tally.so/r/BEdLx4" not in pdf_text
    assert reader.metadata is not None
    assert reader.metadata.title == "Client Tender Pack — Stage 1 Desktop Estimating Aid"
    assert reader.metadata.author == "UK Fire Door Estimating Desk"
    audit = main.run_track1_client_output_audit(
        str(xlsx), str(pdf), building, failed, excluded, {}, [], 1, 0
    )
    assert audit["integrity_pass"] is True
    assert audit["quote_blocked"] is True
    assert audit["excel_integrity"] is True and audit["pdf_integrity"] is True


def test_track1_unknown_ops_triage_is_deterministic_and_does_not_call_ai(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Track 1 attempted an external AI triage call")

    monkeypatch.setattr(main, "_ops_openrouter_triage", forbidden)
    monkeypatch.setattr(main, "_ops_gemini_triage", forbidden)

    result = asyncio.run(main._ops_triage_unknown(None, "A redacted test event"))
    assert result["tier"] == 1
    assert "deterministic Track 1" in result["cause"]


def test_trial_client_files_are_watermarked_and_not_named_as_tender_pack(tmp_path):
    building = {
        "job_id": "TEST-TRIAL-001",
        "estimate_date": "20 Dec 2026",
        "building_name": "Synthetic test site",
        "client_company": "Synthetic contractor",
        "estimate_reference_standard": "Not stated",
        "all_status_records": [
            {"door_id": "D003", "floor": "Ground floor - Store", "rating": "FD60S",
             "status": "pass", "findings": "No defect", "page": 1}
        ],
        "is_trial": True,
    }
    xlsx = tmp_path / "TEST-TRIAL-001_SAMPLE_PREVIEW_v1.xlsx"
    pdf = tmp_path / "TEST-TRIAL-001_SAMPLE_PREVIEW_v1.pdf"
    generate_client_tender_schedule(building, str(xlsx))
    generate_client_tender_pack_pdf(building, str(pdf))

    wb = openpyxl.load_workbook(xlsx, data_only=True)
    values = [str(cell.value or "") for ws_i in wb.worksheets for row in ws_i.iter_rows() for cell in row]
    assert "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION" in values
    wb.close()

    text = " ".join(" ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages).split())
    assert "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION" in text
    assert "CLIENT_TENDER_PACK" not in xlsx.name
    assert "CLIENT_TENDER_PACK" not in pdf.name


def test_scope_only_exclusion_does_not_become_safety_hold_or_block_valid_failed_door():
    raw = [
        {"door_id": "D-EXT-01", "status": "excluded", "findings": "External non-fire timber door outside fire compartmentation scope", "required_works": "No fire-door remedial work"},
        {"door_id": "D-INT-01", "status": "fail", "findings": "Fire door closer defective", "required_works": "Replace closer"},
    ]
    failed, _passed, _no_access, _not_inspected, excluded, _warnings = main.process_extracted_doors(raw)
    assert [d["door_id"] for d in failed] == ["D-INT-01"]
    assert len(excluded) == 1 and excluded[0]["hazard_hold"] is False
    needs_review, reasons = main.shared_review_decision([], failed, excluded, 2, 2, rates_source="profile_confirmed")
    assert not any("safety hazard hold" in reason.lower() for reason in reasons)
    assert failed[0]["is_unmapped"] is True


def test_actual_client_pdf_bytes_keep_unknown_rating_page_and_unmapped_fail_closed(tmp_path):
    from generators import generate_client_tender_pack_pdf
    from pypdf import PdfReader
    import io
    target = tmp_path / "layout-regression.pdf"
    building = {"job_id": "LAYOUT-001", "estimate_date": "24 Dec 2026",
                "all_status_records": [{"door_id": "D-99", "floor": "Level 4 / North corridor",
                    "rating": "Unknown", "status": "fail", "findings": "Observed defect",
                    "remedial_action": "Indicative action — specification not supplied",
                    "is_unmapped": True, "page": 12}]}
    generate_client_tender_pack_pdf(building, str(target))
    pdf_bytes = target.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(io.BytesIO(pdf_bytes))
    text = " ".join(" ".join(page.extract_text() or "" for page in reader.pages).split())
    assert "Unknown" in text and "Unknow n" not in text and "Pag e" not in text
    assert "Page" in text and "12" in text
    assert "|" in text  # status-count groups retain visible separators
    assert "UNMAPPED — spec required" in text
    assert "Safety hold — do not disturb" not in text


def test_test_flag_alone_does_not_enable_trial_outputs_or_trial_gating():
    import inspect
    source = inspect.getsource(main)
    assert "job.is_trial or job.is_test" not in source
    assert "bool(job.is_trial)" in source
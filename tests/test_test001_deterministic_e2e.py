"""Track 1 no-paid-API parser regressions based on TEST-001's table geometry."""
from __future__ import annotations

import io
import json
from pathlib import Path

import openpyxl
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.engine.deterministic_parser import parse_csv_bytes, parse_pdf_bytes, parse_xlsx_bytes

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
    assert result["doors"][0]["floor"] == "First floor - Office 2"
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

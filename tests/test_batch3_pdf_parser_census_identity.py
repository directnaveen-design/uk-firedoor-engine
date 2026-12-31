"""Batch 3 (PR #45) regression suite: PDF structural parser, census parity, door identity & action-contradiction hardening."""
from __future__ import annotations

import asyncio
import io
from decimal import Decimal

import openpyxl
import pytest
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from PIL import Image

import app.engine.deterministic_parser as dp
import engine_guard
import generators
import main


def _make_pdf(pages_fn) -> bytes:
    """Create an in-memory PDF where pages_fn(c) draws pages."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    pages_fn(c)
    c.save()
    return buf.getvalue()


def _make_blank_pages_pdf(num_pages: int) -> bytes:
    buf = io.BytesIO()
    w = PdfWriter()
    for _ in range(num_pages):
        w.add_blank_page(width=595, height=842)
    w.write(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# P2-01: Page-scoped pipe-card parsing (never suppress later tables)
# ---------------------------------------------------------------------------

def test_p2_01_pipe_cards_page1_and_table_page2_both_extracted():
    def draw(c):
        c.setFont("Helvetica", 10)
        c.drawString(40, 780, "DOOR FD-01 | Ground Lobby | FD30S Single Leaf FAIL")
        c.drawString(40, 760, "Specified Remedial Works")
        c.drawString(40, 745, "• Replace 1x overhead closer")
        c.showPage()
        # Page 2: ordinary grid table
        c.setFont("Helvetica", 10)
        x_cols = [40, 120, 240, 320, 400, 560]
        y_top, y_mid, y_bot = 780, 755, 730
        for y in (y_top, y_mid, y_bot):
            c.line(x_cols[0], y, x_cols[-1], y)
        for x in x_cols:
            c.line(x, y_top, x, y_bot)
        headers = ["Door ID", "Location", "Rating", "Status", "Findings"]
        row = ["FD-02", "First Floor", "FD60S", "PASS", "Satisfactory"]
        for i, h in enumerate(headers):
            c.drawString(x_cols[i] + 4, y_mid + 8, h)
        for i, val in enumerate(row):
            c.drawString(x_cols[i] + 4, y_bot + 8, val)
        c.showPage()

    parsed = dp.parse_pdf_bytes(_make_pdf(draw))
    ids = {d["door_id"] for d in parsed["doors"]}
    assert "FD-01" in ids
    assert "FD-02" in ids


# ---------------------------------------------------------------------------
# P2-02: Vertical key-value cards run independently of summary tables
# ---------------------------------------------------------------------------

def test_p2_02_summary_pass_vs_vertical_card_fail_same_page_raises_contradiction():
    def draw(c):
        c.setFont("Helvetica", 9)
        x_cols = [40, 120, 240, 320, 400, 550]
        y_top, y_mid, y_bot = 780, 758, 736
        for y in (y_top, y_mid, y_bot):
            c.line(x_cols[0], y, x_cols[-1], y)
        for x in x_cols:
            c.line(x, y_top, x, y_bot)
        for i, h in enumerate(["Door ID", "Location", "Rating", "Status", "Findings"]):
            c.drawString(x_cols[i] + 4, y_mid + 6, h)
        for i, v in enumerate(["FD-10", "Corridor", "FD30S", "PASS", "Looks ok"]):
            c.drawString(x_cols[i] + 4, y_bot + 6, v)
        # Vertical card for the same door below the summary table
        c.drawString(40, 680, "Door ID: FD-10")
        c.drawString(40, 665, "Location: Corridor")
        c.drawString(40, 650, "Rating: FD30S")
        c.drawString(40, 635, "Status: FAIL")
        c.drawString(40, 620, "Findings: Closer leaking oil")
        c.drawString(40, 605, "Proposed Action: Replace 1x overhead closer")
        c.showPage()

    parsed = dp.parse_pdf_bytes(_make_pdf(draw))
    fd10 = [d for d in parsed["doors"] if d["door_id"] == "FD-10"]
    assert len(fd10) == 1
    assert fd10[0]["status"] == "fail"
    assert fd10[0]["pass_defect_contradiction"] is True
    assert any("PASS_STATUS_DEFECT_CONTRADICTION" in r for r in parsed["_review_reasons"])


# ---------------------------------------------------------------------------
# P2-03: Independent source-level census before AI extraction
# ---------------------------------------------------------------------------

def test_p2_03_source_pdf_census_catches_ai_omitted_door():
    def draw(c):
        c.setFont("Helvetica", 10)
        c.drawString(40, 780, "Door Schedule")
        c.drawString(40, 760, "FD-01 | Lobby | PASS")
        c.drawString(40, 740, "FD-02 | Stairwell | FAIL")
        c.showPage()

    pdf_bytes = _make_pdf(draw)
    census = main.compute_source_pdf_census(pdf_bytes)
    assert census["independent_total"] == 2
    assert set(census["unique_ids"]) == {"FD-01", "FD-02"}


# ---------------------------------------------------------------------------
# P2-04: Mixed digital + large image page OCR HOLD
# ---------------------------------------------------------------------------

def test_p2_04_mixed_digital_and_large_image_page_triggers_ocr_hold():
    img = Image.new("RGB", (600, 800), color="white")
    img_reader = ImageReader(img)

    def draw(c):
        c.drawImage(img_reader, 20, 40, width=540, height=700)
        c.setFont("Helvetica", 10)
        c.drawString(40, 780, "Door ID: FD-01")
        c.drawString(40, 765, "Location: Main Lobby")
        c.drawString(40, 750, "Rating: FD30S")
        c.drawString(40, 735, "Status: PASS")
        c.showPage()

    pdf_bytes = _make_pdf(draw)
    parsed = dp.parse_pdf_bytes(pdf_bytes)
    assert parsed["page_classifications"] == ["MIXED"]
    assert any("MIXED_PAGE_LARGE_IMAGE_REVIEW" in r for r in parsed["_review_reasons"])

    _text, sufficient = engine_guard.smart_extract_text_and_density(pdf_bytes, 1)
    assert sufficient is False


# ---------------------------------------------------------------------------
# P2-05: Overlap preserved in recursive byte splitting
# ---------------------------------------------------------------------------

def test_p2_05_recursive_byte_split_preserves_overlap(monkeypatch):
    pdf_bytes = _make_blank_pages_pdf(4)
    reader = PdfReader(io.BytesIO(pdf_bytes))
    monkeypatch.setattr(main, "MAX_GEMINI_RAW_CHUNK_BYTES", 100)  # Force recursive split
    slices = main._split_slice_by_bytes(reader, 0, 4, overlap=1)
    assert len(slices) >= 3
    starts = [sp for sp, _ in slices]
    # Verify adjacent splits overlap (page 2 appears in both left and right halves).
    assert any(starts[i] <= starts[i - 1] + len(PdfReader(io.BytesIO(slices[i - 1][1])).pages) - 1 for i in range(1, len(starts)))


# ---------------------------------------------------------------------------
# P2-06 / P3-13 / P4-06: Composite door_uid, block/floor preservation & DUPLICATE_DOOR_ID
# ---------------------------------------------------------------------------

def test_p2_06_p3_13_p4_06_composite_door_uid_duplicate_hold_and_no_sumif_merge(tmp_path):
    raw_doors = [
        {"door_id": "FD-01", "block": "Block A", "floor": "Ground", "location": "Lobby", "rating": "FD30S", "status": "fail", "findings": "Bad closer", "required_works": "Replace 1 closer", "page": 1, "est_time_minutes": 30, "materials": [{"part_code": "CLOSER", "qty": 1, "unit_cost_gbp": "40.00"}]},
        {"door_id": "FD-01", "block": "Block A", "floor": "First", "location": "Landing", "rating": "FD30S", "status": "fail", "findings": "Bad seal", "required_works": "Replace 1 seal", "page": 2, "est_time_minutes": 20, "materials": [{"part_code": "SEAL", "qty": 1, "unit_cost_gbp": "15.00"}]},
    ]
    failed, _p, _na, _ni, _ex, warnings = main.process_extracted_doors(raw_doors)
    assert len(failed) == 2
    uid0, uid1 = failed[0]["door_uid"], failed[1]["door_uid"]
    assert uid0 != uid1
    assert "BLOCK-A" in uid0 and "GROUND" in uid0
    assert "BLOCK-A" in uid1 and "FIRST" in uid1
    assert failed[0]["block"] == "Block A" and failed[0]["floor"] == "Ground"
    assert failed[1]["block"] == "Block A" and failed[1]["floor"] == "First"
    assert any("DUPLICATE_DOOR_ID" in w for w in warnings)

    # Verify generators.py SUMIF/door_mat/door_mins never merge distinct composite door_uids.
    for idx, d in enumerate(failed):
        for m in d["materials"]:
            m["is_unmapped"] = False
            m["unit_cost_gbp"] = "40.00" if idx == 0 else "15.00"
            m["unit_labour_mins"] = 30 if idx == 0 else 20
            m["description"] = "Closer" if idx == 0 else "Seal"
            m["unit"] = "Unit"
            m["pack_rule"] = "UNIT"
            m["mat_billing_qty"] = 1
            m["lab_install_qty"] = 1
        d["has_est_time"] = True
        d["labour_mins"] = 30 if idx == 0 else 20
        d["is_unmapped"] = False

    b_info = {
        "job_id": "fd_uid_test",
        "release_state": "READY",
        "building_name": "Composite Test",
        "hourly_rate": "60.00",
        "material_markup": "0.00",
        "site_fee": "0.00",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
        "all_status_records": failed,
        "quote_totals": {
            "status": "REQUOTE_READY",
            "hourly_rate_gbp": "60.00",
            "material_markup_pct": "0",
            "vat_treatment": "standard",
            "net_total_gbp": "105.00",
            "vat_total_gbp": "21.00",
            "gross_total_gbp": "126.00",
            "material_lines": [
                {"door_id": "FD-01", "door_uid": uid0, "part_code": "CLOSER", "description": "Closer", "unit": "Unit", "pack_rule": "UNIT", "qty": 1, "mat_billing_qty": 1, "lab_install_qty": 1, "unit_labour_mins": 30, "unit_cost_gbp": "40.00"},
                {"door_id": "FD-01", "door_uid": uid1, "part_code": "SEAL", "description": "Seal", "unit": "Unit", "pack_rule": "UNIT", "qty": 1, "mat_billing_qty": 1, "lab_install_qty": 1, "unit_labour_mins": 20, "unit_cost_gbp": "15.00"},
            ],
        },
    }
    xlsx = tmp_path / "uid.xlsx"
    generators.generate_client_tender_schedule(b_info, str(xlsx))
    wb = openpyxl.load_workbook(xlsx, data_only=True)
    sched = wb["Client_Tender_Schedule"]
    mat_by_uid = {sched.cell(r, 1).value: Decimal(str(sched.cell(r, 14).value)) for r in (2, 3)}
    min_by_uid = {sched.cell(r, 1).value: int(sched.cell(r, 15).value) for r in (2, 3)}
    wb.close()
    assert mat_by_uid[uid0] == Decimal("40.00")
    assert mat_by_uid[uid1] == Decimal("15.00")
    assert min_by_uid[uid0] == 30
    assert min_by_uid[uid1] == 20


# ---------------------------------------------------------------------------
# P2-07: Strict fire-rating allowlist
# ---------------------------------------------------------------------------

def test_p2_07_non_canonical_fire_ratings_flagged():
    for raw, expected_kind, expected_reason in (
        ("Not Applicable", "not_applicable", "NOT_APPLICABLE_FIRE_RATING"),
        ("Non-Fire Door", "non_fire", "NON_FIRE_RATING_CLASSIFICATION"),
        ("30 min", "minute_only", "AMBIGUOUS_MINUTE_RATING"),
        ("Mystery", "unrecognized", "UNRECOGNIZED_FIRE_RATING"),
    ):
        _val, kind = dp.classify_fire_rating(raw)
        assert kind == expected_kind
        door = dp._door({"door_id": "FD-01", "status": "pass", "rating": raw}, 1)
        assert expected_reason in door["_review_reasons_list"]

    val, kind = dp.classify_fire_rating("FD30S")
    assert (val, kind) == ("FD30S", "canonical")
    val2, kind2 = dp.classify_fire_rating("EI60-S")
    assert (val2, kind2) == ("EI60S", "canonical")


# ---------------------------------------------------------------------------
# P2-08 / P4-07: Unified UK Door-ID grammar
# ---------------------------------------------------------------------------

def test_p2_08_p4_07_unified_door_id_grammar():
    for good in ("D1", "FD1", "FD-001", "A-101", "A/01", "A/101", "B1-024", "GF-01", "L1/023"):
        assert dp._is_door_id(good) is True, f"Expected valid Door ID: {good}"
    for num in ("101", "001"):
        assert dp._is_door_id(num, allow_numeric=True) is True
        assert dp._is_door_id(num, allow_numeric=False) is False
    for bad in ("BS-476", "EN-1634", "ISO-9001", "FD30S", "EI60S", "SW1A 1AA", "2026-12-31"):
        assert dp._is_door_id(bad, allow_numeric=True) is False, f"Expected rejected ID: {bad}"


# ---------------------------------------------------------------------------
# P2-09: Scope inherited_schedule_keys to verified continuations
# ---------------------------------------------------------------------------

def test_p2_09_appendix_headerless_table_does_not_inherit_stale_schedule_keys():
    def draw(c):
        c.setFont("Helvetica", 9)
        x_cols = [40, 120, 240, 320, 400, 550]
        for y in (780, 758, 736):
            c.line(x_cols[0], y, x_cols[-1], y)
        for x in x_cols:
            c.line(x, 780, x, 736)
        for i, h in enumerate(["Door ID", "Location", "Rating", "Status", "Findings"]):
            c.drawString(x_cols[i] + 4, 764, h)
        for i, v in enumerate(["FD-01", "Lobby", "FD30S", "PASS", "OK"]):
            c.drawString(x_cols[i] + 4, 742, v)
        c.showPage()
        # Page 2: Appendix with unrelated headerless 2-column legend table
        c.setFont("Helvetica", 10)
        c.drawString(40, 790, "Appendix A: Legend")
        ax = [40, 160, 420]
        for y in (770, 748, 726):
            c.line(ax[0], y, ax[-1], y)
        for x in ax:
            c.line(x, 770, x, 726)
        c.drawString(44, 754, "P1")
        c.drawString(164, 754, "Urgent priority")
        c.drawString(44, 732, "P2")
        c.drawString(164, 732, "Standard priority")
        c.showPage()

    parsed = dp.parse_pdf_bytes(_make_pdf(draw))
    assert [d["door_id"] for d in parsed["doors"]] == ["FD-01"]


# ---------------------------------------------------------------------------
# P2-10: Non-overlapping dynamic coordinate column x-ranges
# ---------------------------------------------------------------------------

def test_p2_10_coordinate_ranges_are_strictly_non_overlapping():
    header_band = [
        {"text": "Door", "x0": 40},
        {"text": "ID", "x0": 62},
        {"text": "Location", "x0": 100},
        {"text": "Rating", "x0": 185},
        {"text": "Status", "x0": 225},
        {"text": "Findings", "x0": 300},
    ]
    ranges = dp._derive_coordinate_column_ranges(header_band)
    assert ranges is not None
    # Verify x ∈ [220, 230) maps uniquely to exactly ONE column (never both rating and status!).
    for x in range(220, 230):
        owners = [col for col, (lo, hi) in ranges.items() if lo <= x < hi]
        assert len(owners) == 1, f"x={x} matched multiple columns: {owners}"


# ---------------------------------------------------------------------------
# P2-11 / P1-07: Enforce 200-page PDF cap in common preflight (even when AI disabled)
# ---------------------------------------------------------------------------

def test_p2_11_p1_07_201_page_pdf_rejected_with_ai_disabled(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    pdf_201 = _make_blank_pages_pdf(201)

    with pytest.raises(ValueError, match="out of bounds"):
        main.validate_pdf_bytes(pdf_201)

    # Directly verify inspect_pdf_once + shared page-cap logic with PRODUCTION_AI_ENABLED=False.
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    reader, total_pages, _scanned = main.inspect_pdf_once(pdf_201)
    assert total_pages == 201
    assert total_pages > main.MAX_PDF_PAGES
    assert not reader.is_encrypted


# ---------------------------------------------------------------------------
# P2-12: Wrapped metadata & anti-role-reuse guard
# ---------------------------------------------------------------------------

def test_p2_12_wrapped_metadata_extraction():
    text = (
        "Client / Managing Agent: Oakwood Residential\n"
        "Property Management Ltd\n"
        "Inspecting Contractor: Meridian Fire Doors\n"
        "Services UK Ltd\n"
        "Site Address: 14 Acacia Avenue\n"
        "Manchester M1 1AA\n"
    )
    meta = dp._extract_document_metadata(text)
    assert meta["end_client_name"] == "Oakwood Residential Property Management Ltd"
    assert meta["contractor_company"] == "Meridian Fire Doors Services UK Ltd"
    assert "14 Acacia Avenue" in meta["site_address"]


# ---------------------------------------------------------------------------
# P2-13: Explicit gap tolerance policy & override
# ---------------------------------------------------------------------------

def test_p2_13_explicit_gap_tolerance_policy_and_override():
    assert "head_lock_hinge_max_mm" in dp.DEFAULT_GAP_TOLERANCES
    assert "threshold_non_smoke_max_mm" in dp.DEFAULT_GAP_TOLERANCES
    assert dp.has_pass_status_defect_contradiction("head gap 5mm") is True
    assert dp.has_pass_status_defect_contradiction("head gap 3.5mm") is False
    # Customer/spec tighter tolerance override flags 3.5mm.
    assert dp.has_pass_status_defect_contradiction("head gap 3.5mm", tolerances={"head_lock_hinge_max_mm": "3.0"}) is True


# ---------------------------------------------------------------------------
# P4-05: PASS + action-only contradiction guard & PDF register preservation
# ---------------------------------------------------------------------------

def test_p4_05_pass_with_action_only_contradiction_and_pdf_register(tmp_path):
    assert dp.has_substantive_remedial_action("Replace closer") is True
    assert dp.has_substantive_remedial_action("Ease and adjust") is True
    assert dp.has_substantive_remedial_action("No remedial action recorded") is False
    assert dp.has_substantive_remedial_action("N/A") is False
    assert dp.has_substantive_remedial_action("None") is False

    door = dp._door({"door_id": "FD-05", "status": "pass", "rating": "FD30S", "proposed_action": "Replace closer"}, 1)
    assert door["status"] == "fail"
    assert door["pass_defect_contradiction"] is True
    assert "PASS_STATUS_DEFECT_CONTRADICTION" in door["_review_reasons_list"]

    # PDF status register must preserve recorded required_works even if raw record says PASS.
    pdf = tmp_path / "register.pdf"
    generators.generate_prework_pdf(
        {
            "job_id": "fd_reg",
            "building_name": "Register Site",
            "all_status_records": [{"door_id": "FD-05", "status": "pass", "rating": "FD30S", "required_works": "Replace closer", "page": 1}],
        },
        [],
        str(pdf),
    )
    from pypdf import PdfReader as _PdfReader
    text = " ".join(p.extract_text() or "" for p in _PdfReader(str(pdf)).pages)
    assert "Replace closer" in text


# ---------------------------------------------------------------------------
# P4-08: Multi-product combined action splitting / guard
# ---------------------------------------------------------------------------

def test_p4_08_multi_product_combined_action_never_collapses_to_single_sku():
    door = dp._door({
        "door_id": "FD-08",
        "status": "fail",
        "rating": "FD30S",
        "proposed_action": "Replace 3 Grade 13 hinges and 1 overhead closer",
        "qty": 3,
    }, 1)
    assert len(door["materials"]) == 2
    assert "DEDICATED_QTY_COLUMN_UNRECONCILED" in door["_review_reasons_list"]
    qtys = [m["qty"] for m in door["materials"]]
    assert qtys == [3, 1]


# ---------------------------------------------------------------------------
# P4-13: Set-based independent census identity parity
# ---------------------------------------------------------------------------

def test_p4_13_same_count_different_id_census_triggers_hold():
    def draw(c):
        c.setFont("Helvetica", 10)
        c.drawString(40, 790, "Door Schedule")
        # Census sees FD-01 and FD-02 in text, while table contains FD-01 and FD-03!
        c.drawString(40, 775, "Scope covers FD-01 and FD-02.")
        x_cols = [40, 120, 240, 320, 400, 550]
        for y in (740, 718, 696, 674):
            c.line(x_cols[0], y, x_cols[-1], y)
        for x in x_cols:
            c.line(x, 740, x, 674)
        for i, h in enumerate(["Door ID", "Location", "Rating", "Status", "Findings"]):
            c.drawString(x_cols[i] + 4, 724, h)
        for i, v in enumerate(["FD-01", "Lobby", "FD30S", "PASS", "OK"]):
            c.drawString(x_cols[i] + 4, 702, v)
        for i, v in enumerate(["FD-03", "Stair", "FD30S", "PASS", "OK"]):
            c.drawString(x_cols[i] + 4, 680, v)
        c.showPage()

    parsed = dp.parse_pdf_bytes(_make_pdf(draw))
    assert any("HOLD_EXTRACTION_INCOMPLETE" in r for r in parsed["_review_reasons"])
    assert "FD-02" in parsed["census"]["missing_ids"]
    assert parsed["needs_review"] is True

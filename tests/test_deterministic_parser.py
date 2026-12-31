import io

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

from app.engine.deterministic_parser import parse_pdf_bytes


def _pdf(tables_by_page):
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    story = []
    for tables in tables_by_page:
        for rows in tables:
            table = Table(rows, repeatRows=1)
            table.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]))
            story.append(table)
        story.append(Table([[" "]]))
    doc.build(story)
    return output.getvalue()


def test_photo_evidence_register_does_not_create_phantom_doors():
    data = _pdf([[
        [["Evidence ref", "Door ID", "Photo", "Description"],
         ["PH-001", "D-01", "photo-1.jpg", "Hinge close-up"]],
    ]])
    result = parse_pdf_bytes(data)
    assert result["doors"] == []
    assert result["quote_blocked"] is True


def test_remedial_register_does_not_create_doors_or_invent_quantity():
    data = _pdf([[
        [["Door ID", "Action code", "Material ref", "Qty"],
         ["D-01", "ADJ", "MAT-01", ""],
         ["D-01", "SEAL", "MAT-02", ""]],
    ]])
    result = parse_pdf_bytes(data)
    assert result["doors"] == []
    assert result["quote_blocked"] is True
    assert all("qty" not in door for door in result["doors"])


def test_block_d_outcome_and_required_action_aliases_reconcile_five_statuses():
    statuses = ["Pass", "Fail", "No Access", "Not Inspected", "Excluded"]
    rows = [["Door Ref", "Location", "Outcome", "Required action"]]
    rows += [[f"D-{i:02d}", "Block D", status, "Check / remediate"] for i, status in enumerate(statuses, 1)]
    result = parse_pdf_bytes(_pdf([[rows]]))
    assert [d["status"] for d in result["doors"]] == [
        "pass", "fail", "no_access", "not_inspected", "excluded"
    ]
    assert all(d["required_works"] == "Check / remediate" for d in result["doors"])


def test_genuine_schedule_invalid_status_fails_closed():
    data = _pdf([[
        [["Door No", "Location", "Survey Status", "Findings"],
         ["D-01", "Block D", "Maybe", "Unknown condition"]],
    ]])
    result = parse_pdf_bytes(data)
    assert len(result["doors"]) == 1
    assert result["doors"][0]["status"] == "unknown"
    assert result["needs_review"] is True
    assert result["quote_blocked"] is True
    assert result["release_state"] == "HOLD_TIER_B_MANUAL"
    assert any("UNSUPPORTED_STATUS" in r for r in result["_review_reasons"])



def test_coordinate_status_column_ignores_trailing_watermark_text_but_not_unknown_leading_status():
    from app.engine.deterministic_parser import _status_column_value

    assert _status_column_value("PASS OSurvey") == "PASS"
    assert _status_column_value("NOT INSPECTED OSurvey") == "NOT INSPECTED"
    assert _status_column_value("NO ACCESSTRoom") == "NO ACCESS"
    assert _status_column_value("Maybe OSurvey") == "Maybe OSurvey"

def test_mixed_digital_and_image_only_page_returns_structured_hold():
    from reportlab.pdfgen import canvas
    from PIL import Image

    image_bytes = io.BytesIO()
    Image.new("RGB", (900, 1200), "white").save(image_bytes, format="PNG")
    image_bytes.seek(0)
    output = io.BytesIO()
    c = canvas.Canvas(output, pagesize=A4)
    c.drawString(40, 800, "Digital cover/header text")
    c.showPage()
    c.drawImage("data:image/png;base64,", 0, 0) if False else None
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".png") as image_file:
        image_file.write(image_bytes.getvalue())
        image_file.flush()
        c.drawImage(image_file.name, 30, 100, width=520, height=650)
        c.showPage()
        c.save()
    result = parse_pdf_bytes(output.getvalue())
    assert result["scanned_pages"] >= 1
    assert result["needs_review"] is True
    assert result["release_state"] == "HOLD_TIER_B_MANUAL"
    assert result["quote_blocked"] is True


def _multiblock_challenge_pdf():
    """Small 8-column fixture mirroring the real four-block challenge layout."""
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import PageBreak, Paragraph, Image
    from reportlab.pdfgen import canvas
    from PIL import Image as PILImage

    styles = getSampleStyleSheet()
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=28, rightMargin=28)
    story = []

    def cell(value):
        return Paragraph(str(value).replace("\n", "<br/>"), styles["BodyText"])

    def schedule(block, rows, status_header="Status"):
        header = [
            "Door ID\nSYNTHETIC TEST DATA", "Level / location", "Door type / marking",
            "Size as recorded", status_header, "Observation / finding",
            "Proposed contractor action", "Evidence",
        ]
        table_rows = [[cell(v) for v in header]]
        table_rows += [[cell(v) for v in row] for row in rows]
        story.append(Paragraph(f"2. DOOR-BY-DOOR SCHEDULE - BLOCK {block}", styles["Heading2"]))
        table = Table(table_rows, repeatRows=1, colWidths=[55, 62, 72, 55, 42, 90, 90, 45])
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("FONTSIZE", (0, 0), (-1, -1), 6),
        ]))
        story.append(table)
        story.append(PageBreak())

    schedule("A", [
        ["A-B1-04\nA-GF-05\nA-GF-06", "B1\nGF\nGF", "Timber\nTimber\nSteel", "2040\n2040\n1981",
         "FAIL\nFAIL\nSYNTHETIC TEST DATA\nFAIL", "Finding A\nFinding B\nFinding C",
         "Action A\nAction B\nAction C", "PH-004\nPH-005\nPH-006"],
        ["A-B2-01", "B2", "Timber", "2040", "PASS\nSYNTHETIC TEST DATA", "No defect recorded",
         "No remedial action listed", "PH-001"],
    ])
    schedule("B", [
        ["B-GF-06", "GF", "Timber", "2040", "NO ACCESS", "Access unavailable", "Revisit", "PH-022"],
        ["B-L1-09", "L1", "Timber", "2040", "NOT INSPECTED", "Not inspected", "Arrange inspection", "PH-025"],
    ])
    schedule("C", [
        ["C-GF-06", "GF", "Steel", "1981", "EXCLUDED", "Quarantined pending review", "Do not disturb", "PH-038"],
        ["C-L1-09", "L1", "Timber", "2040", "FAIL", "Height requires reconciliation", "Verify dimensions", "PH-041"],
    ])
    schedule("D", [
        ["D-L3-16", "L3", "Timber", "2040", "PASS", "No defect recorded", "No remedial action listed", "PH-064"],
        ["D-L2-15", "L2", "Steel", "1981", "FAIL", "Closer defect", "Confirm approved model", "PH-063"],
    ], status_header="Outcome\nSYNTHETIC TEST DATA")

    # Remedial work register: deliberately no status column, so it is not a schedule.
    story.append(Paragraph("3. PROVISIONAL REMEDIAL WORK REGISTER", styles["Heading2"]))
    remedial = [
        ["Door ID", "Action code", "Recorded work description", "Material ref", "Quantity", "Unit", "Labour min/unit", "Evidence"],
        ["C-GF-06", "SEAL", "Replace seal", "MAT-01", "", "m", "", "PH-038"],
        ["A-B2-01", "CHECK", "Check closer", "MAT-02", "1", "item", "20", "PH-001"],
    ]
    story.append(Table([[cell(v) for v in row] for row in remedial], repeatRows=1))
    story.append(PageBreak())

    # Photo evidence register: PH references must never become door IDs.
    story.append(Paragraph("4. PHOTO EVIDENCE REGISTER", styles["Heading2"]))
    evidence = [
        ["Evidence ref", "Door ID", "Location", "Description", "Schedule page"],
        ["PH-001", "A-B2-01", "B2", "Closer photo", "4"],
        ["PH-064", "D-L3-16", "L3", "Door photo", "11"],
    ]
    story.append(Table([[cell(v) for v in row] for row in evidence], repeatRows=1))
    story.append(PageBreak())

    story.append(Paragraph("5. Limitations", styles["Heading2"]))
    story.append(Paragraph(
        "6. Addendum A1 supersedes A-L1-09 action line. Conflicting instruction requires manual reconciliation.",
        styles["BodyText"],
    ))
    story.append(PageBreak())

    # A large embedded image creates the image-only challenge page.
    image_buffer = io.BytesIO()
    PILImage.new("RGB", (900, 1100), "white").save(image_buffer, format="PNG")
    image_buffer.seek(0)
    story.append(Paragraph("Challenge Appendix - image-only field note", styles["Heading2"]))
    story.append(Image(image_buffer, width=470, height=570))

    def watermark(pdf_canvas, _doc):
        pdf_canvas.saveState()
        pdf_canvas.setFont("Helvetica-Bold", 24)
        pdf_canvas.setFillGray(0.82)
        pdf_canvas.translate(300, 420)
        pdf_canvas.rotate(32)
        pdf_canvas.drawCentredString(0, 0, "SYNTHETIC TEST DATA - NOT FOR TENDER")
        pdf_canvas.restoreState()

    doc.build(story, onFirstPage=watermark, onLaterPages=watermark)
    return output.getvalue()


def test_realistic_four_block_schedule_extracts_hyphenated_and_stacked_door_ids():
    from collections import Counter

    result = parse_pdf_bytes(_multiblock_challenge_pdf())
    doors = result["doors"]

    assert len(doors) == 10
    assert Counter(door["status"] for door in doors) == {
        "fail": 5, "pass": 2, "no_access": 1, "not_inspected": 1, "excluded": 1,
    }
    assert {"A-B1-04", "A-GF-05", "A-GF-06", "D-L3-16"} <= {
        door["door_id"] for door in doors
    }
    assert not any(door["door_id"].startswith("PH-") for door in doors)
    assert result["needs_review"] is True
    assert result["quote_blocked"] is True
    assert any("addendum" in reason.lower() for reason in result["_review_reasons"])
    assert any("Image/scanned content" in reason for reason in result["_review_reasons"])
    assert all("qty" not in door and "unit_cost_gbp" not in door for door in doors)


def test_stacked_schedule_row_with_mismatched_status_count_is_held_not_guessed():
    data = _pdf([[
        [["Door ID", "Location", "Status", "Findings"],
         ["A-B1-04\nA-GF-05", "Block A", "FAIL", "Ambiguous stacked row"]],
    ]])
    result = parse_pdf_bytes(data)

    assert result["doors"] == []
    assert result["needs_review"] is True
    assert result["quote_blocked"] is True
    assert any("STACKED_ROW_ALIGNMENT_UNSAFE" in reason for reason in result["_review_reasons"])
    assert any("ZERO_DOORS_DIAGNOSTIC" in reason for reason in result["_review_reasons"])


def test_status_cell_watermark_fragments_are_normalised_only_within_one_edit():
    from app.engine.deterministic_parser import _status_tokens_in_cell

    assert _status_tokens_in_cell("NOT INSPAECTE D") == ["not inspected"]
    assert _status_tokens_in_cell("AEXCLUDED") == ["excluded"]
    assert _status_tokens_in_cell("EXCTLUDED") == ["excluded"]
    assert _status_tokens_in_cell("A\nEXCTLUDED") == ["excluded"]
    assert _status_tokens_in_cell("NOT INSPECTED-D") == ["not inspected"]
    assert _status_tokens_in_cell("NO A\nCCES\nS") == ["no access"]
    assert _status_tokens_in_cell("NOT I\nNSPE\nCTED") == ["not inspected"]
    assert _status_tokens_in_cell("Maybe") == []


def test_wrapped_schedule_headers_extract_location_rating_and_finding_without_bleed():
    rows = [[
        "Door ID", "Level/locatio\nn", "Door type / marking", "Status",
        "Observation/fi\nnding", "Proposed contractor action",
    ], ["D-41", "Level 2 / East corridor", "FD30S", "FAIL",
        "Closer does not latch; gap recorded", "Replace closer after specification review"]]
    result = parse_pdf_bytes(_pdf([[rows]]))
    assert len(result["doors"]) == 1
    door = result["doors"][0]
    assert door["location"] == "Level 2 / East corridor"
    assert door["rating"] == "FD30S"
    assert door["findings"] == "Closer does not latch; gap recorded"
    assert door["required_works"] == "Replace closer after specification review"


def test_survey_standard_recognises_bs_8214_slash_bs_9999():
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, Spacer
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    story = [Paragraph("Standard: BS 8214/BS 9999", getSampleStyleSheet()["Normal"]), Spacer(1, 8),
             Table([["Door ID", "Location", "Status", "Findings"], ["D-42", "Level 1", "PASS", "No defect"]])]
    doc.build(story)
    result = parse_pdf_bytes(output.getvalue())
    assert result["survey_standard"] == "BS 8214/BS 9999"


def test_metric_length_counts_and_quoted_signs_extract_exact_qty():
    from app.engine.deterministic_parser import _split_action_items

    single = _split_action_items(
        "Supply and fit 1x 5.2m single-leaf perimeter set (3x 2.1m lengths) "
        "of 15x4mm combined intumescent & brush smoke seal."
    )
    assert len(single) == 1
    assert single[0]["qty"] == 3
    assert single[0]["unit"] == "Length"

    dbl = _split_action_items(
        "Renew 1x double-leaf perimeter & meeting stile set (8.4m / 4x 2.1m lengths) "
        "of 20x4mm combined intumescent & brush smoke seal."
    )
    assert len(dbl) == 1
    assert dbl[0]["qty"] == 4
    assert dbl[0]["unit"] == "Length"

    sign1 = _split_action_items(
        "Supply and fix 1x 'Fire Door Keep Locked' BS EN ISO 7010 mandatory circular sign (76mm dia, rigid PVC)."
    )
    assert sign1[0]["qty"] == 1

    sign2 = _split_action_items(
        "Supply and fix 2x \u2018Fire Door Keep Shut\u2019 BS EN ISO 7010 circular signs (76mm dia) to both faces."
    )
    assert sign2[0]["qty"] == 2

    drop = _split_action_items(
        "Supply and fit 1x Lorient LAS8001si automatic drop-down acoustic/smoke seal (915mm) to close 11.5mm threshold gap."
    )
    assert drop[0]["qty"] == 1


@pytest.mark.parametrize(
    "clause",
    [
        "Supply 1.5 packs of intumescent strips",
        "Replace 0.5 unit closer",
        "Install 2x 5.2m perimeter strips",
        "Install 3x 2.1m lengths each",
        "Install 3x 2.1m lengths per door",
        "Replace 2 units and install 3x 2.1m lengths",
        "Install approximately 3 lengths of strip",
        "Install 2-3 lengths of strip",
        "Install 1.5 lengths of strip",
    ],
)
def test_ambiguous_fractional_and_mixed_qty_clauses_fail_closed(clause):
    from app.engine.deterministic_parser import _clause_qty_and_unit, _split_action_items

    qty, _unit = _clause_qty_and_unit(clause)
    assert qty is None
    items = _split_action_items(clause)
    assert len(items) == 1
    assert items[0]["qty"] is None


def test_pure_ease_and_adjust_emits_labour_marker_without_collapsing_material_clauses():
    from app.engine.deterministic_parser import _is_pure_ease_adjust_action, _split_action_items

    pure_cases = [
        # #14
        "Ease and adjust door leaf on new hinges to bring 5.0mm hinge-side perimeter gap within <=3.0mm tolerance.",
        # #21 (re-pinned jamb allowed)
        "Ease and adjust leaf on re-pinned jamb to close 4.5mm hinge gap to <=3.0mm.",
        # #48
        "Ease and adjust leaf on re-hung hinges to bring 5.0mm hinge gap within <=3.0mm tolerance.",
    ]
    for clause in pure_cases:
        assert _is_pure_ease_adjust_action(clause) is True
        items = _split_action_items(clause)
        assert items == [{
            "part_code": "LABOUR_EASE_ADJUST",
            "part_needed": clause,
            "custom_description": clause,
            "qty": 1,
            "unit": "Adjustment",
        }]

    # #41: pack behind hinges + fit 3mm hardwood lipping + seals
    mixed_41 = (
        "Ease and adjust pair on hinge jambs (pack behind hinges) and fit 3mm hardwood lipping "
        "to leaf heads to reduce 6.5mm meeting gap and 5.5mm head gap to <=3.0mm "
        "(existing intact 15x4mm seals retained)."
    )
    assert _is_pure_ease_adjust_action(mixed_41) is False
    assert _split_action_items(mixed_41)[0]["part_code"] == "UNMAPPED"

    # Multi-clause: pure adjust + replace closer must preserve both separately
    multi = _split_action_items(
        "Ease and adjust leaf on re-pinned jamb to close 4.5mm hinge gap to <=3.0mm; "
        "replace closer with 1x EN3-5 closer"
    )
    assert len(multi) == 2
    assert multi[0]["part_code"] == "LABOUR_EASE_ADJUST"
    assert multi[0]["qty"] == 1
    assert multi[0]["unit"] == "Adjustment"
    assert multi[1]["part_code"] == "UNMAPPED"
    assert multi[1]["qty"] == 1
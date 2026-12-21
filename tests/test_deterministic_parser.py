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
    with pytest.raises(ValueError, match="Unsupported or missing inspection status"):
        parse_pdf_bytes(data)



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

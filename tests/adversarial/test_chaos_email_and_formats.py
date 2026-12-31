"""Adversarial chaos tests: Email threads, multi-format surveys, Bolster/BORIS photo cards, XLSX, CSV, DOCX."""
from __future__ import annotations

import asyncio
import io
import zipfile

import openpyxl
import pytest
from PIL import Image
from reportlab.lib.colors import HexColor, black, white
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet

import main
from app.engine.deterministic_parser import (
    parse_csv_bytes,
    parse_docx_bytes,
    parse_pdf_bytes,
    parse_source_bytes,
    parse_xlsx_bytes,
)
from app.engine.email_preprocessor import classify_attachments, sanitize_email_text, strip_subject_prefixes
from generators import generate_client_tender_schedule, set_safe_text_cell


def _make_photo_png(color=(120, 140, 160), size=(400, 300)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_bytes(paragraphs: list[str], table_rows: list[list[str]]) -> bytes:
    def _esc(s: str) -> str:
        return (
            s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    p_xml = "".join(f"<w:p><w:r><w:t>{_esc(p)}</w:t></w:r></w:p>" for p in paragraphs)
    tr_xml = ""
    for row in table_rows:
        tc_xml = "".join(
            f"<w:tc><w:p><w:r><w:t>{_esc(cell)}</w:t></w:r></w:p></w:tc>" for cell in row
        )
        tr_xml += f"<w:tr>{tc_xml}</w:tr>"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}<w:tbl>{tr_xml}</w:tbl></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def test_email_thread_fwd_re_disclaimer_logo_and_separate_rate_card():
    raw_email = (
        "Subject: Fwd: Re: FW: Highfield Court Fire Door Survey\n"
        "Hi Team,\n\n"
        "Please price the attached survey PDF using our attached rate card.\n"
        "Labour rate: £62/hr.\n\n"
        "-----Original Message-----\n"
        "From: old@example.co.uk\n"
        "Sent: 01 Dec 2026\n"
        "To: quotes@example.co.uk\n"
        "Old quoted labour rate: £99/hr. Ignore this.\n"
        "\nCONFIDENTIALITY NOTICE\n"
        "This email and any attachments are confidential and privileged.\n"
        "Registered in England No. 12345678.\n"
    )
    assert strip_subject_prefixes("Fwd: Re: FW: Highfield Court") == "Highfield Court"
    san = sanitize_email_text(raw_email)
    assert san["stripped_quote_chain"] is True
    assert "£99/hr" not in san["clean_text"]
    assert "£62/hr" in san["clean_text"]
    assert "confidential and privileged" not in san["clean_text"].lower()

    att = classify_attachments(
        [
            {"filename": "logo.png", "content_type": "image/png", "size_bytes": 12400, "is_inline": True},
            {"filename": "linkedin_icon.jpg", "content_type": "image/jpeg", "size_bytes": 4200},
            {"filename": "contractor_rate_card_2026.xlsx", "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "size_bytes": 18000},
            {"filename": "Highfield_Court_Survey.pdf", "content_type": "application/pdf", "size_bytes": 240000},
        ],
        raw_email,
    )
    assert att["hold_code"] is None
    assert len(att["survey_files"]) == 1 and att["survey_files"][0]["filename"] == "Highfield_Court_Survey.pdf"
    assert att["has_separate_rate_card"] is True
    assert len(att["rate_card_files"]) == 1
    assert set(att["ignored_inline_images"]) == {"logo.png", "linkedin_icon.jpg"}


@pytest.mark.parametrize(
    "link",
    [
        "https://wetransfer.com/downloads/abc123def456",
        "https://company.sharepoint.com/:b:/s/surveys/doc.pdf",
        "https://drive.google.com/file/d/1AbCdEfGhIj/view",
    ],
)
def test_link_only_email_emits_hold_missing_attachment_without_crash(link):
    email_text = f"Hi Team,\nPlease download the survey PDF here: {link}\nThanks!"
    att = classify_attachments(
        [{"filename": "logo.png", "content_type": "image/png", "size_bytes": 9000, "is_inline": True}],
        email_text,
    )
    assert att["link_only_email"] is True
    assert att["hold_code"] == "HOLD_MISSING_ATTACHMENT"
    assert att["external_links"] == [link]

    # Also verify _execute_pipeline_core handles link-only cleanly without raising.
    status_updates = []

    class _Resp:
        status_code = 200
        headers = {"content-length": "10"}

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=65536):
            yield b"%PDF-1.4\n"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _FakeHttp:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *_a, **_kw):
            return _Resp()

        async def delete(self, *_a, **_kw):
            return _Resp()

    async def _claim(*_a):
        return True, False

    async def _update(_c, _j, payload):
        status_updates.append(dict(payload))

    class _Tracker:
        def __init__(self, *_a):
            pass

        async def update(self, *_a, **_kw):
            pass

        async def append_status(self, *_a, **_kw):
            pass

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(main.httpx, "AsyncClient", _FakeHttp)
        monkey.setattr(main, "claim_job_processing", _claim)
        monkey.setattr(main, "update_job_status", _update)
        monkey.setattr(main, "TelegramJobTracker", _Tracker)
        monkey.setattr(main, "start_job_heartbeat", lambda *_a: None)
        monkey.setattr(main, "stop_job_heartbeat", _noop_async)
        job = main.ProcessJobRequest(
            job_id="fd_linkonly1",
            customer_id="00000000-0000-4000-8000-000000000001",
            source_format="pdf",
            email_text=email_text,
            attachments_meta=[{"filename": "logo.png", "content_type": "image/png", "size_bytes": 9000, "is_inline": True}],
        )
        asyncio.run(main._execute_pipeline_core(job, {}))
    finally:
        monkey.undo()
    assert any(u.get("release_state") == "HOLD_MISSING_ATTACHMENT" for u in status_updates)


async def _noop_async(*_a, **_kw):
    return None


def test_bolster_photo_heavy_door_card_pdf_is_mixed_not_scanned_hold():
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    png = ImageReader(io.BytesIO(_make_photo_png(size=(450, 350))))

    # Page 1: image covers >35% of A4 page + digital Bolster-style door card text
    c.drawImage(png, 40, 40, width=w - 80, height=h * 0.42)
    c.setFillColor(black)
    c.setFont("Helvetica", 10)
    y = h - 60
    for line in [
        "Client / End-User: Northern Housing Group",
        "Site Address: Millbrook House, Leeds, LS1 2AB",
        "Inspection Date: 18 December 2026",
        "Standard: BS 8214:2026",
        "",
        "Door ID: FD-01",
        "Location: Ground Floor Lobby",
        "Fire Rating: FD30S",
        "Status: Fail",
        "Defects: Damaged intumescent strip",
        "Proposed Action: Replace 3 lengths intumescent strip",
    ]:
        c.drawString(45, y, line)
        y -= 16
    c.showPage()

    # Page 2: second photo-heavy door card
    c.drawImage(png, 40, 40, width=w - 80, height=h * 0.42)
    c.setFont("Helvetica", 10)
    y = h - 60
    for line in [
        "Door ID: FD-02",
        "Location: First Floor Landing",
        "Fire Rating: FD60S",
        "Status: Pass",
        "Defects: None",
        "Proposed Action: No remedial action recorded",
    ]:
        c.drawString(45, y, line)
        y -= 16
    c.showPage()
    c.save()

    parsed = parse_pdf_bytes(buf.getvalue())
    assert parsed["page_classifications"] == ["MIXED"] * 2
    assert parsed["scanned_pages"] == 0
    assert len(parsed["doors"]) == 2
    assert [d["door_id"] for d in parsed["doors"]] == ["FD-01", "FD-02"]
    assert parsed["release_state"] == "READY"
    assert not any("MIXED_PAGE_LARGE_IMAGE_REVIEW" in r for r in parsed["_review_reasons"])
    assert any("EVIDENCE_PHOTOS_PRESENT" in w for w in parsed["advisory_warnings"])


def test_stacked_pdf_rows_across_page_break_stitch_cleanly():
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24)
    st = getSampleStyleSheet()["Normal"]
    st.fontSize = 8
    header = ["Door ID", "Location", "Rating", "Status", "Findings", "Proposed Action"]
    rows_p1 = [header] + [
        [f"FD-{i:02d}", f"Floor 1 Room {i}", "FD30S", "Fail", "Closer leaking", "Fit 1x overhead closer"]
        for i in range(1, 5)
    ]
    rows_p2 = [
        [f"FD-{i:02d}", f"Floor 2 Room {i}", "FD60S", "Fail", "Seal damaged", "Replace 2 lengths fin seal"]
        for i in range(5, 9)
    ]
    t1 = Table(rows_p1, colWidths=[60, 120, 60, 60, 150, 200])
    t2 = Table(rows_p2, colWidths=[60, 120, 60, 60, 150, 200])
    ts = TableStyle([("GRID", (0, 0), (-1, -1), 0.5, black), ("BACKGROUND", (0, 0), (-1, 0), HexColor("#E2E8F0"))])
    t1.setStyle(ts)
    t2.setStyle(ts)
    from reportlab.platypus import PageBreak
    doc.build([Paragraph("Door Schedule", st), t1, PageBreak(), t2])

    parsed = parse_pdf_bytes(buf.getvalue())
    assert len(parsed["doors"]) == 8
    assert sorted(d["door_id"] for d in parsed["doors"]) == [f"FD-{i:02d}" for i in range(1, 9)]


def test_messy_multitab_xlsx_merged_hidden_conflicting_and_formula_neutralization(tmp_path):
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Schedule_A"
    ws1.merge_cells("A1:E1")
    ws1["A1"] = "Client Fire Door Survey Export"
    ws1.append(["Notes", "", "", "", ""])
    ws1.append(["Door ID", "Location", "Fire Rating", "Status", "Actions"])
    ws1.append(["FD-01", "=1+1 West Wing", "FD30S", "Fail", "Replace 2x Grade 13 hinges"])
    ws1.append(["FD-02", "+44 7700 900123 Lobby", "FD60S", "Pass", "@SUM(1,2) No action"])

    ws2 = wb.create_sheet("Schedule_B_Rev2")
    ws2.append(["Door ID", "Location", "Status", "Defects", "Actions"])
    ws2.append(["FD-03", "Plant Room", "Fail", "Missing sign", "Fit 1x Fire Door Keep Shut sign"])

    ws_hidden = wb.create_sheet("Internal_Hidden")
    ws_hidden.sheet_state = "hidden"
    ws_hidden.append(["Door ID", "Status"])
    ws_hidden.append(["FD-99", "Fail"])

    buf = io.BytesIO()
    wb.save(buf)
    parsed = parse_xlsx_bytes(buf.getvalue())
    assert any("Hidden worksheet" in r for r in parsed["_review_reasons"])
    assert any("CONFLICTING_SURVEY_TABS" in r for r in parsed["_review_reasons"])
    assert parsed["needs_review"] is True
    assert all(d["door_id"] != "FD-99" for d in parsed["doors"])
    assert {d["door_id"] for d in parsed["doors"]} == {"FD-01", "FD-02", "FD-03"}

    # Verify our output XLSX neutralizes formula prefixes with quotePrefix=True and ZERO literal apostrophe.
    out_xlsx = tmp_path / "safe_out.xlsx"
    b_info = {
        "job_id": "fd_xlsxsafe1",
        "release_state": "HOLD",
        "building_name": "Test Site",
        "all_status_records": parsed["doors"],
    }
    generate_client_tender_schedule(b_info, str(out_xlsx))
    out_wb = openpyxl.load_workbook(out_xlsx, data_only=False)
    ws_out = out_wb["Client_Tender_Schedule"]
    locs = {ws_out.cell(r, 2).value: ws_out.cell(r, 3) for r in range(2, ws_out.max_row + 1)}
    assert locs["FD-01"].value == "=1+1 West Wing" and locs["FD-01"].quotePrefix is True
    assert locs["FD-02"].value == "[REDACTED_PHONE] Lobby"
    c_plus = openpyxl.Workbook().active["A1"]
    set_safe_text_cell(c_plus, "+1+2 Lobby")
    assert c_plus.value == "+1+2 Lobby" and c_plus.quotePrefix is True and c_plus.data_type == "s"
    out_wb.close()

    # Check direct set_safe_text_cell on @SUM too
    wb_tmp = openpyxl.Workbook()
    c_at = wb_tmp.active["A1"]
    set_safe_text_cell(c_at, "@SUM(1,2)")
    assert c_at.value == "@SUM(1,2)" and c_at.quotePrefix is True and c_at.data_type == "s"


def test_csv_utf8_bom_semicolon_and_cp1252_pound():
    bom_semi = "\ufeffDoor ID;Location;Status;Defects;Actions\nFD-01;Reception;Fail;Worn seal;Fit 2x drop seal £45.00\n".encode("utf-8")
    res_utf8 = parse_csv_bytes(bom_semi)
    assert len(res_utf8["doors"]) == 1
    assert "£45.00" in res_utf8["doors"][0]["actions_verbatim"]
    assert res_utf8["doors"][0]["materials"][0]["qty"] == 2

    cp1252_bytes = "Door ID,Location,Status,Defects,Actions\nFD-02,Core B,Fail,Broken closer,Fit 1x overhead closer £89.50\n".encode("cp1252")
    res_cp = parse_csv_bytes(cp1252_bytes)
    assert "cp1252" in res_cp["_parser"]
    assert "£89.50" in res_cp["doors"][0]["actions_verbatim"]


def test_docx_tables_and_mid_document_addendum():
    docx_bytes = _make_docx_bytes(
        paragraphs=[
            "Client / End-User: Midlands NHS Trust",
            "Site Address: Queen Victoria Wing, Birmingham, B2 4QA",
            "Inspection Date: 12 December 2026",
            "Standard: BS 8214:2026",
            "Addendum B2: Door FD-02 requires amended FD60S acoustic seal confirmation.",
        ],
        table_rows=[
            ["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions"],
            ["FD-01", "Ward 3", "FD30S", "Fail", "Missing signage", "Fit 1x Fire Door Keep Shut sign"],
            ["FD-02", "Corridor", "FD60S", "Pass", "None", "No remedial action recorded"],
        ],
    )
    parsed = parse_source_bytes(docx_bytes, "docx")
    assert parsed["_parser"] == "docx-deterministic"
    assert len(parsed["doors"]) == 2
    assert parsed["survey_standard"] == "BS 8214:2026"
    assert any("addendum" in r.lower() for r in parsed["_review_reasons"])
    assert parsed["needs_review"] is True

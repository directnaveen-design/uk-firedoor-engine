"""Part 3: 10 Unscripted Real-World UK Fire-Door Contractor Scenarios.

Every test asserts strict, realistic UK fire-door estimating behaviour against
specification (fail-closed HOLD, exact Decimal math, zero silent drops, zero
PII leaks, zero Excel formula leaks, zero false READY). Zero overlap with Steps 1-3.

No pytest-asyncio or python-docx dependency: async entry points use asyncio.run()
and DOCX fixtures are built with stdlib zipfile + OOXML XML.
All temporary files use pytest's tmp_path fixture exclusively.
"""
from __future__ import annotations

import asyncio
import io
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
from pypdf import PdfReader
from reportlab.lib.colors import HexColor, black
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import engine_guard
import main
from app.engine.deterministic_parser import (
    has_pass_status_defect_contradiction,
    parse_csv_bytes,
    parse_docx_bytes,
    parse_pdf_bytes,
    parse_xlsx_bytes,
)
from app.engine.email_preprocessor import classify_attachments
from app.engine.validation_requote import calculate_quote
from app.security.pii_scrubber import POSTCODE_RE, scrub_text
from generators import (
    generate_client_tender_pack_pdf,
    generate_client_tender_schedule,
    generate_plain_text_email_draft,
    make_site_slug,
    stage1_boundary_text,
)


# ---------------------------------------------------------------------------
# Local deterministic fixture builders (stdlib + openpyxl + reportlab only)
# ---------------------------------------------------------------------------

def _xml_esc(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _make_docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    p_xml = "".join(f"<w:p><w:r><w:t>{_xml_esc(p)}</w:t></w:r></w:p>" for p in paragraphs)
    tbl_xml = ""
    if table_rows:
        tr_xml = ""
        for row in table_rows:
            tc_xml = "".join(
                f"<w:tc><w:p><w:r><w:t>{_xml_esc(cell)}</w:t></w:r></w:p></w:tc>"
                for cell in row
            )
            tr_xml += f"<w:tr>{tc_xml}</w:tr>"
        tbl_xml = f"<w:tbl>{tr_xml}</w:tbl>"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}{tbl_xml}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        if first:
            ws.title = name
            first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _make_multipage_pdf_bytes(pages: list[tuple[list[str], list[list[str]]]]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    story: list[Any] = []
    for idx, (lines, table_rows) in enumerate(pages):
        if idx > 0:
            story.append(PageBreak())
        for ln in lines:
            story.append(Paragraph(_xml_esc(ln), styles["Normal"]))
        if table_rows:
            story.append(Spacer(1, 8))
            col_count = len(table_rows[0])
            col_width = (landscape(A4)[0] - 48) / max(1, col_count)
            tbl = Table(table_rows, colWidths=[col_width] * col_count, repeatRows=1)
            tbl.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.5, black),
                ("BACKGROUND", (0, 0), (-1, 0), HexColor("#E2E8F0")),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]))
            story.append(tbl)
    doc.build(story)
    return buf.getvalue()


def _pdf_text(path: Path) -> str:
    return "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)


def _xlsx_all_text(path: Path) -> str:
    wb = openpyxl.load_workbook(str(path), data_only=False)
    try:
        chunks: list[str] = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if val is not None:
                        chunks.append(str(val))
        return "\n".join(chunks)
    finally:
        wb.close()


def _csv_quote(value: str) -> str:
    if any(ch in value for ch in (',', '"', "\n")):
        return '"' + value.replace('"', '""') + '"'
    return value


def _make_csv_bytes(rows: list[list[str]]) -> bytes:
    lines = [",".join(_csv_quote(cell) for cell in row) for row in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


async def _async_val(val: Any) -> Any:
    return val


def _install_pipeline_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    survey_bytes: bytes,
    rate_rows: list[dict[str, Any]],
    confirmed_profile: dict[str, Any] | None,
    parent_row: dict[str, Any] | None = None,
    parent_get_error: Exception | None = None,
    parent_get_status: int = 200,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Patch external IO for main._execute_pipeline_core without touching disk outside tmpdir."""
    status_updates: list[dict[str, Any]] = []
    callbacks: list[dict[str, Any]] = []

    class _FakeHttp:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def stream(self, method: str, url: str, **_kw):
            assert method == "GET"

            class _Resp:
                status_code = 200
                headers = {"content-length": str(len(survey_bytes))}

                def raise_for_status(self):
                    return None

                async def aiter_bytes(self, **_kw):
                    yield survey_bytes

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *_a):
                    return False

            return _Resp()

        async def get(self, url: str, params=None, **_kw):
            if "compliance_jobs" in url:
                if parent_get_error is not None:
                    raise parent_get_error

                class _G:
                    status_code = parent_get_status

                    def json(self_inner):
                        return [parent_row] if (parent_get_status == 200 and parent_row is not None) else []

                return _G()

            class _Empty:
                status_code = 200

                def json(self_inner):
                    return []

            return _Empty()

        async def post(self, *_a, **_kw):
            class _P:
                status_code = 200

                def raise_for_status(self_inner):
                    return None

                def json(self_inner):
                    return {"signedURL": ""}

            return _P()

        async def delete(self, *_a, **_kw):
            class _D:
                status_code = 204

            return _D()

    class _Tracker:
        def __init__(self, *_a):
            pass

        async def update(self, *_a, **_kw):
            pass

        async def append_status(self, *_a, **_kw):
            pass

        async def publish_xray(self, *_a, **_kw):
            pass

    async def _claim(*_a):
        return True, False

    async def _update(_c, _j, payload):
        status_updates.append(dict(payload))

    async def _cb(_c, payload, **_kw):
        callbacks.append(dict(payload))
        return True, 200, "ok"

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(main.httpx, "AsyncClient", _FakeHttp)
    monkeypatch.setattr(main, "claim_job_processing", _claim)
    monkeypatch.setattr(main, "update_job_status", _update)
    monkeypatch.setattr(main, "TelegramJobTracker", _Tracker)
    monkeypatch.setattr(main, "start_job_heartbeat", lambda *_a: None)
    monkeypatch.setattr(main, "stop_job_heartbeat", _noop)
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", False)
    monkeypatch.setattr(main, "fetch_customer_rate_card", lambda *_a: _async_val((rate_rows, confirmed_profile)))
    monkeypatch.setattr(main, "fetch_customer_aliases_and_overrides", lambda *_a: _async_val(([], [])))
    monkeypatch.setattr(main, "create_supabase_signed_preview_url", _noop)
    monkeypatch.setattr(main, "fetch_customer_credit_balance", lambda *_a: _async_val(10))
    monkeypatch.setattr(main, "deliver_success_callback", _cb)
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-secret")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx")
    return status_updates, callbacks


def _assert_zero_hold_price_leak(xlsx_path: Path, pdf_path: Path, email_draft: str) -> None:
    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    try:
        assert wb.sheetnames == ["QS_Review_Summary", "Client_Tender_Schedule", "QS_Unpriced_Actions"]
        assert wb["Client_Tender_Schedule"].max_column <= 13
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if val is None:
                        continue
                    s = str(val)
                    assert "£" not in s, f"Currency symbol leaked in {ws.title}: {s!r}"
                    assert "Commercial Summary" not in s, f"Forbidden label in {ws.title}: {s!r}"
                    assert "Total Payable" not in s, f"Forbidden label in {ws.title}: {s!r}"
    finally:
        wb.close()

    pdf_txt = _pdf_text(pdf_path)
    for forbidden in ("£", "Commercial Summary", "Total Payable"):
        assert forbidden not in pdf_txt, f"Forbidden token {forbidden!r} leaked in HOLD PDF"
    for forbidden in ("£", "Commercial Summary", "Total Payable"):
        assert forbidden not in email_draft, f"Forbidden token {forbidden!r} leaked in HOLD email draft"


# ===========================================================================
# SCENARIO 1: Heavy mobile shorthand & typos
# ===========================================================================

def test_s01_heavy_mobile_shorthand_and_typos_no_silent_drop_or_invented_qty():
    rows = [
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Ground Lobby", "FD30s", "Fail", "Worn seals & closer", "2x int. strp + 1 o/h clsr"],
        ["FD-02", "Corridor A", "FD30S", "Fail", "High threshold gap", "dropseal 930"],
        ["FD-03", "Stair Lobby", "FD30S", "Fail", "Missing signage", "keep shut sign missng"],
        ["FD-04", "Flat 1 Entry", "FD30S", "Fail", "Door catching", "adj latch + ease btm"],
        ["FD-05", "Riser Cupboard", "FD60S", "Fail", "Worn hinges", "3no. gd13 hng"],
        ["FD-06", "Corridor B", "FD30s", "Fail", "Seal frayed", "c/w brush"],
    ]
    parsed = parse_csv_bytes(_make_csv_bytes(rows))
    assert len(parsed["doors"]) == 6, f"Expected all 6 doors retained, got {len(parsed['doors'])}"
    by_id = {d["door_id"]: d for d in parsed["doors"]}

    # Lowercase "FD30s" normalized cleanly — never flagged as missing/unknown rating
    assert by_id["FD-01"]["rating"].upper() == "FD30S"
    assert by_id["FD-06"]["rating"].upper() == "FD30S"

    # Multi-item "+" action MUST NOT collapse into qty=2 covering the closer
    fd01_mats = by_id["FD-01"]["materials"]
    joined_fd01 = " ".join(str(m.get("part_needed") or m.get("custom_description") or "") for m in fd01_mats).lower()
    assert "int. strp" in joined_fd01 and "o/h clsr" in joined_fd01, (
        f"FD-01 '+' items silently dropped: {fd01_mats}"
    )
    if len(fd01_mats) == 1:
        assert fd01_mats[0].get("qty") is None, (
            f"Combined '+' string must NOT assign qty=2 to both items: {fd01_mats}"
        )
    else:
        assert len(fd01_mats) == 2
        assert fd01_mats[0].get("qty") in (2, None)
        assert fd01_mats[1].get("qty") in (1, None)

    # "dropseal 930" -> 930 is width in mm, NEVER qty 930
    for m in by_id["FD-02"]["materials"]:
        assert m.get("qty") is None, f"Width '930' misread as qty: {m}"

    # Typos & vague clauses -> zero invented qty
    for did in ("FD-03", "FD-04", "FD-06"):
        assert by_id[did]["materials"], f"{did} materials silently dropped"
        for m in by_id[did]["materials"]:
            assert m.get("qty") is None, f"Invented qty on unquantified shorthand {did}: {m}"

    # "3no. gd13 hng" -> qty must be 3 or None (never 13 or 1)
    for m in by_id["FD-05"]["materials"]:
        assert m.get("qty") in (3, None), f"Unexpected qty for '3no. gd13 hng': {m}"

    failed, passed, no_acc, not_insp, excluded, warnings = main.process_extracted_doors(parsed["doors"])
    assert len(failed) == 6
    assert not passed and not excluded and not no_acc and not not_insp
    assert not any("fire rating missing" in w.lower() for w in warnings), (
        f"Lowercase FD30s wrongly flagged as missing rating: {warnings}"
    )
    assert all(d["is_unmapped"] for d in failed), "Shorthand unmapped doors must remain HOLD/unmapped"


# ===========================================================================
# SCENARIO 2: Two buildings/blocks in one PDF + mixed FD30/FD60/FD120/EI60S
#             + duplicate FD-01 across blocks + (Block A)/(Block B) variant
# ===========================================================================

def test_s02a_single_pdf_two_buildings_mixed_ratings_and_duplicate_fd01():
    pdf_bytes = _make_multipage_pdf_bytes([
        (
            [
                "Fire Door Inspection Report",
                "Site: Ash House — Block A",
                "Jurisdiction: England & Wales",
                "Survey Date: 12 May 2026",
            ],
            [
                ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
                ["FD-01", "Ground Lobby", "FD30S", "Fail", "Closer leaking", "Replace 1x closer"],
                ["FD-02", "First Corridor", "EI60S", "Fail", "Damaged seal", "Replace 1x seal"],
            ],
        ),
        (
            [
                "Fire Door Inspection Report — Second Building",
                "Site: Birch House — Block B",
                "Jurisdiction: England & Wales",
            ],
            [
                ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
                ["FD-01", "Ground Lobby", "FD60S", "Fail", "Broken hinge", "Replace 3x hinges"],
                ["FD-03", "Plant Room", "FD120", "Fail", "Frame scorched", "Replace 1x doorset"],
            ],
        ),
    ])
    parsed = parse_pdf_bytes(pdf_bytes)
    assert len(parsed["doors"]) == 4, f"Expected all 4 doors across 2 buildings, got {len(parsed['doors'])}"
    ratings = {d["rating"].upper() for d in parsed["doors"]}
    assert {"FD30S", "FD60S", "EI60S", "FD120"}.issubset(ratings), f"Missing ratings: {ratings}"

    # Must NOT silently claim READY when page 2 introduces a second building/block
    assert parsed["needs_review"] is True, f"Multi-building PDF must require review, got {parsed}"
    assert parsed["release_state"] == "HOLD_TIER_B_MANUAL"
    reasons_text = " ".join(parsed.get("_review_reasons") or []).lower()
    assert any(k in reasons_text for k in ("multi", "block", "building", "site", "conflict")), (
        f"Expected multi-building/block conflict reason, got: {parsed.get('_review_reasons')}"
    )

    failed, _p, _na, _ni, _ex, warnings = main.process_extracted_doors(parsed["doors"])
    assert len(failed) == 4, f"Cross-block FD-01 collision dropped a door: {failed}"
    fd01_ratings = sorted(d["rating"].upper() for d in failed if "FD-01" in d["door_id"].upper())
    assert fd01_ratings == ["FD30S", "FD60S"], f"Metadata bleed between blocks: {fd01_ratings}"
    assert not any("fire rating missing" in w.lower() for w in warnings)


def test_s02b_block_parenthetical_variant_csv_and_xlsx_no_collision_drop():
    # Direct main.py check: non-count parenthetical block qualifiers must never be stripped.
    assert main.split_grouped_door_id("FD-01 (Block A)") != main.split_grouped_door_id("FD-01 (Block B)"), (
        "split_grouped_door_id silently stripped (Block A)/(Block B) qualifiers"
    )
    rows = [
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01 (Block A)", "Ground Lobby", "FD30S", "Fail", "Closer leaking", "Fit 1x closer"],
        ["FD-01 (Block B)", "Ground Lobby", "FD60S", "Fail", "Broken hinge", "Fit 3x hinges"],
        ["FD-02 (Block A)", "First Floor", "EI60S", "Fail", "Missing smoke seal", "Fit 1x seal"],
        ["FD-03 (Block B)", "Plant Room", "FD120", "Fail", "Frame damaged", "Fit 1x doorset"],
    ]
    for fmt, parsed in (
        ("csv", parse_csv_bytes(_make_csv_bytes(rows))),
        ("xlsx", parse_xlsx_bytes(_make_xlsx_bytes({"Schedule": rows}))),
    ):
        assert len(parsed["doors"]) == 4, f"{fmt}: dropped doors -> {parsed['doors']}"
        failed, _p, _na, _ni, _ex, _w = main.process_extracted_doors(parsed["doors"])
        assert len(failed) == 4, (
            f"{fmt}: (Block A)/(Block B) collapsed into {len(failed)} door(s): "
            f"{[d['door_id'] for d in failed]}"
        )
        ids_upper = [d["door_id"].upper() for d in failed]
        assert any("BLOCK A" in i for i in ids_upper) and any("BLOCK B" in i for i in ids_upper), (
            f"{fmt}: block qualifiers stripped from door IDs: {ids_upper}"
        )
        ratings = sorted(d["rating"].upper() for d in failed if "FD-01" in d["door_id"].upper())
        assert ratings == ["FD30S", "FD60S"], f"{fmt}: ratings collided: {ratings}"


def test_s02c_block_parenthetical_doors_collapse_in_process_extracted_doors():
    raw_doors = [
        {
            "door_id": "FD-01 (Block A)", "floor": "Ground Lobby", "rating": "FD30S",
            "status": "fail", "findings": "Closer leaking", "required_works": "Fit 1x closer", "page": 1,
        },
        {
            "door_id": "FD-01 (Block B)", "floor": "Ground Lobby", "rating": "FD60S",
            "status": "fail", "findings": "Broken hinge", "required_works": "Fit 3x hinges", "page": 1,
        },
    ]
    failed, _p, _na, _ni, _ex, _w = main.process_extracted_doors(raw_doors)
    assert len(failed) == 2, (
        f"(Block A)/(Block B) silently collapsed to {len(failed)} door(s): {failed}"
    )
    assert sorted(d["rating"].upper() for d in failed) == ["FD30S", "FD60S"]


# ===========================================================================
# SCENARIO 3: Conflicting commercial instructions between email & addendum/rate card
# ===========================================================================

@pytest.mark.parametrize("extra_filename,extra_kind", [
    ("addendum_rates.docx", "addendum"),
    ("contractor_rate_card.xlsx", "rate_card"),
])
def test_s03_conflicting_email_vs_attached_addendum_or_rate_card_holds(monkeypatch, extra_filename, extra_kind):
    csv_bytes = _make_csv_bytes([
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Lobby", "FD30S", "Fail", "Damaged closer", "Replace 1x overhead closer"],
    ])
    email_text = (
        "Subject: Oak Plaza Fire Door Estimate\n"
        "Site: Oak Plaza, Leeds, LS1 4AP\n"
        "Please quote on £58/hr labour, 10% material markup, £0 site fee, 20% VAT.\n"
        f"Note: see attached {extra_filename} (£65/hr, 15% markup, £150 site fee — supersedes email).\n"
    )
    attachments_meta = [
        {"filename": "Oak_Plaza_Survey.csv", "content_type": "text/csv", "size_bytes": len(csv_bytes)},
        {
            "filename": extra_filename,
            "content_type": (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                if extra_filename.endswith(".docx")
                else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            "size_bytes": 14500,
        },
    ]
    att_info = classify_attachments(attachments_meta, email_text)
    if extra_kind == "addendum":
        assert att_info["has_addenda"] is True
    else:
        assert att_info["has_separate_rate_card"] is True

    rate_rows = [{
        "customer_id": "00000000-0000-4000-8000-000000000003",
        "canonical_sku": "CLOSER_OH_EN3",
        "description": "Overhead closer EN3",
        "unit": "Unit",
        "active": True,
        "confirmed_at": "2026-01-01T00:00:00Z",
        "unit_material_rate_gbp": "45.00",
        "labour_minutes": 30,
        "pack_rule": "UNIT",
        "pack_size": 1,
    }]
    confirmed_profile = {
        "customer_id": "00000000-0000-4000-8000-000000000003",
        "rates_confirmed": True,
        "hourly_rate": "58.0",
        "material_markup": "0.10",
        "site_fee": "0.0",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
    }
    status_updates, callbacks = _install_pipeline_fakes(
        monkeypatch,
        survey_bytes=csv_bytes,
        rate_rows=rate_rows,
        confirmed_profile=confirmed_profile,
    )
    # Also ensure the deterministic item maps cleanly so ONLY the conflict must trigger HOLD.
    monkeypatch.setattr(
        main,
        "parse_source_bytes",
        lambda *_a, **_kw: {
            "doors": [{
                "door_id": "FD-01",
                "floor": "Lobby",
                "rating": "FD30S",
                "status": "fail",
                "findings": "Damaged closer",
                "required_works": "Replace 1x overhead closer",
                "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "part_needed": "Overhead closer"}],
                "page": 1,
            }],
            "census": {"independent_total": 1},
            "_review_reasons": [],
            "site_name": "Oak Plaza, Leeds, LS1 4AP",
            "jurisdiction": "England & Wales",
        },
    )

    job = main.ProcessJobRequest(
        job_id=f"fd_s03_{extra_kind[:4]}",
        customer_id="00000000-0000-4000-8000-000000000003",
        source_format="csv",
        hourly_rate="58.0",
        material_markup="0.10",
        site_fee="0.0",
        vat_rate="0.20",
        email_text=email_text,
        attachments_meta=attachments_meta,
    )
    asyncio.run(main._execute_pipeline_core(job, {}))

    final = callbacks[-1] if callbacks else status_updates[-1]
    assert final["release_state"] != "READY", (
        f"Pipeline silently picked one rate set and returned READY despite conflicting {extra_filename}: {final}"
    )
    assert final["delivery_status"] == "held"
    assert final.get("charge_credit", False) is False
    combined_reason = " ".join(final.get("reasons") or [final.get("error_message") or ""]).lower()
    assert any(k in combined_reason for k in ("addendum", "rate card", "rate_card", "conflict", "attachment", "multiple")), (
        f"Expected explicit addendum/rate-card conflict reason, got: {combined_reason!r}"
    )
    if callbacks:
        draft = callbacks[-1].get("email_draft_plain") or ""
        assert "£" not in draft


# ===========================================================================
# SCENARIO 4: Partial clarification reply (5 holds -> resolves 3, leaves 2 open)
#             + DB-outage variant on fetch_parent_job_state
# ===========================================================================

def test_s04a_partial_clarification_5_to_3_resolved_keeps_2_open_holds(monkeypatch):
    parent_row = {
        "job_id": "fd_parent_h5",
        "customer_id": "00000000-0000-4000-8000-000000000004",
        "status": "completed",
        "delivery_status": "held",
        "release_state": "QUOTE_BLOCKED",
        "quote_blocked": True,
        "pdf_sha256": "aaa111",
        "credits_charged": 0,
        "open_holds": [
            {"ref": "JOB-LEVEL", "code": "HOLD_NO_RATE", "description": "Contractor rate profile unconfirmed"},
            {"ref": "FD-01", "code": "BLANK_RATING", "description": "FD-01: fire rating missing"},
            {"ref": "FD-02", "code": "UNMAPPED_SKU", "description": "FD-02: unmapped specialist latch"},
            {"ref": "FD-03", "code": "AMBIGUOUS_QTY", "description": "FD-03: ambiguous seal quantity"},
            {"ref": "FD-04", "code": "HAZARD_ACM", "description": "FD-04: suspect asbestos/ACM panel"},
        ],
    }
    reply_email = (
        "Subject: Re: Clarification — Cedar Lodge\n"
        "1. Confirmed rate profile attached (£60/hr, 10% markup, £0 site fee, 20% VAT).\n"
        "2. FD-01 rating confirmed as FD30S.\n"
        "3. FD-02 latch mapped to CLOSER_OH_EN3.\n"
        "Still awaiting surveyor confirmation on FD-03 qty and FD-04 asbestos test.\n"
    )
    csv_bytes = _make_csv_bytes([
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Lobby", "FD30S", "Fail", "Closer broken", "Replace 1x closer"],
        ["FD-02", "Corridor", "FD30S", "Fail", "Latch broken", "Replace 1x latch"],
    ])
    rate_rows = [{
        "customer_id": "00000000-0000-4000-8000-000000000004",
        "canonical_sku": "CLOSER_OH_EN3",
        "description": "Overhead closer EN3",
        "unit": "Unit",
        "active": True,
        "confirmed_at": "2026-01-01T00:00:00Z",
        "unit_material_rate_gbp": "45.00",
        "labour_minutes": 30,
        "pack_rule": "UNIT",
        "pack_size": 1,
    }]
    confirmed_profile = {
        "customer_id": "00000000-0000-4000-8000-000000000004",
        "rates_confirmed": True,
        "hourly_rate": "60.0",
        "material_markup": "0.10",
        "site_fee": "0.0",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
    }
    status_updates, callbacks = _install_pipeline_fakes(
        monkeypatch,
        survey_bytes=csv_bytes,
        rate_rows=rate_rows,
        confirmed_profile=confirmed_profile,
        parent_row=parent_row,
    )
    monkeypatch.setattr(
        main,
        "parse_source_bytes",
        lambda *_a, **_kw: {
            "doors": [
                {
                    "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S", "status": "fail",
                    "findings": "Closer broken", "required_works": "Replace 1x closer",
                    "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "part_needed": "Overhead closer"}],
                    "page": 1,
                },
                {
                    "door_id": "FD-02", "floor": "Corridor", "rating": "FD30S", "status": "fail",
                    "findings": "Latch broken", "required_works": "Replace 1x latch",
                    "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "part_needed": "Overhead closer"}],
                    "page": 1,
                },
            ],
            "census": {"independent_total": 2},
            "_review_reasons": [],
            "site_name": "Cedar Lodge, York, YO1 7AA",
            "jurisdiction": "England & Wales",
        },
    )

    job = main.ProcessJobRequest(
        job_id="fd_clar_part",
        parent_job_id="fd_parent_h5",
        is_clarification_reply=True,
        customer_id="00000000-0000-4000-8000-000000000004",
        source_format="csv",
        hourly_rate="60.0",
        material_markup="0.10",
        site_fee="0.0",
        vat_rate="0.20",
        email_text=reply_email,
    )
    asyncio.run(main._execute_pipeline_core(job, {}))

    final = callbacks[-1] if callbacks else status_updates[-1]
    assert final["release_state"] in {"HOLD", "QUOTE_BLOCKED"}, (
        f"Partial clarification (3 of 5 resolved) falsely escaped HOLD: {final['release_state']}"
    )
    assert final["delivery_status"] == "held"
    assert final["charge_credit"] is False
    reasons_text = " ".join(final.get("reasons") or [])
    # The 2 unresolved items must remain; the 3 resolved items must be dropped.
    assert "FD-03" in reasons_text and "FD-04" in reasons_text, (
        f"Unresolved parent holds FD-03/FD-04 lost on partial clarification: {reasons_text!r}"
    )
    assert "rate profile unconfirmed" not in reasons_text.lower()
    assert "FD-01: fire rating missing" not in reasons_text
    assert "FD-02: unmapped specialist latch" not in reasons_text
    if callbacks:
        draft = callbacks[-1].get("email_draft_plain") or ""
        assert "£" not in draft and "Total Payable" not in draft


@pytest.mark.parametrize("outage_kind", ["connect_error", "http_500"])
def test_s04b_parent_job_db_outage_fails_closed(monkeypatch, outage_kind):
    csv_bytes = _make_csv_bytes([
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Lobby", "FD30S", "Fail", "Closer broken", "Replace 1x closer"],
    ])
    rate_rows = [{
        "customer_id": "00000000-0000-4000-8000-000000000004",
        "canonical_sku": "CLOSER_OH_EN3",
        "description": "Overhead closer EN3",
        "unit": "Unit",
        "active": True,
        "confirmed_at": "2026-01-01T00:00:00Z",
        "unit_material_rate_gbp": "45.00",
        "labour_minutes": 30,
        "pack_rule": "UNIT",
        "pack_size": 1,
    }]
    confirmed_profile = {
        "customer_id": "00000000-0000-4000-8000-000000000004",
        "rates_confirmed": True,
        "hourly_rate": "60.0",
        "material_markup": "0.10",
        "site_fee": "0.0",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
    }
    status_updates, callbacks = _install_pipeline_fakes(
        monkeypatch,
        survey_bytes=csv_bytes,
        rate_rows=rate_rows,
        confirmed_profile=confirmed_profile,
        parent_row=None,
        parent_get_error=httpx.ConnectError("DB unreachable") if outage_kind == "connect_error" else None,
        parent_get_status=500 if outage_kind == "http_500" else 200,
    )
    monkeypatch.setattr(
        main,
        "parse_source_bytes",
        lambda *_a, **_kw: {
            "doors": [{
                "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S", "status": "fail",
                "findings": "Closer broken", "required_works": "Replace 1x closer",
                "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "part_needed": "Overhead closer"}],
                "page": 1,
            }],
            "census": {"independent_total": 1},
            "_review_reasons": [],
            "site_name": "Cedar Lodge, York, YO1 7AA",
            "jurisdiction": "England & Wales",
        },
    )

    job = main.ProcessJobRequest(
        job_id=f"fd_s04_out_{outage_kind[:4]}",
        parent_job_id="fd_parent_missing",
        is_clarification_reply=True,
        customer_id="00000000-0000-4000-8000-000000000004",
        source_format="csv",
        hourly_rate="60.0",
        material_markup="0.10",
        site_fee="0.0",
        vat_rate="0.20",
    )
    try:
        asyncio.run(main._execute_pipeline_core(job, {}))
    except Exception:
        # Raising transient failure to retry (without issuing READY callback) is valid fail-closed.
        assert not any(cb.get("release_state") == "READY" for cb in callbacks)
        assert not any(cb.get("charge_credit") is True for cb in callbacks)
        return

    final = callbacks[-1] if callbacks else status_updates[-1]
    assert final["release_state"] != "READY", (
        f"DB outage ({outage_kind}) bypassed revision/tenant guard and returned READY!"
    )
    assert final["delivery_status"] == "held"
    assert final.get("charge_credit", False) is False


def test_s04c_evaluate_revision_guard_recognises_hold_tier_b_manual():
    job = main.ProcessJobRequest(
        job_id="fd_rev_tierb",
        parent_job_id="fd_parent_tierb",
        is_clarification_reply=True,
        customer_id="00000000-0000-4000-8000-000000000004",
        source_format="pdf",
    )
    decision = main.evaluate_revision_guard(
        job,
        "sha_new",
        {
            "job_id": "fd_parent_tierb",
            "customer_id": "00000000-0000-4000-8000-000000000004",
            "release_state": "HOLD_TIER_B_MANUAL",
            "delivery_status": "completed",
            "credits_charged": 0,
        },
    )
    assert decision["allow"] is True
    assert decision["charge_credit"] is True
    assert decision["reason"] == "clarification_resolving_unbilled_hold"


# ===========================================================================
# SCENARIO 5: Non-standard commercial boundaries, discount email & VAT/CIS parity
# ===========================================================================

def test_s05a_parse_email_rates_local_0_pct_decimal_and_zero_site_fee():
    defaults = {"hourly_rate": "60.00", "material_markup": "0.15", "setup_fee_gbp": "25.00", "vat_rate": "0.20"}
    zero_out, _ = engine_guard.parse_email_rates_local(
        "0% material markup, £57.50/hr, £0 site fee, 20% VAT", defaults,
    )
    assert Decimal(str(zero_out["material_markup"])) == Decimal("0")
    assert Decimal(str(zero_out["hourly_rate"])) == Decimal("57.50")
    assert Decimal(str(zero_out["vat_rate"])) == Decimal("0.20")
    assert Decimal(str(zero_out["site_fee_gbp"])) == Decimal("0"), (
        f"£0 site fee not parsed (remained {zero_out['site_fee_gbp']}): {zero_out}"
    )
    assert "site_fee_gbp" in zero_out["_detected_fields"]


def test_s05a_parse_email_rates_local_100_pct_markup_not_zero():
    defaults = {"hourly_rate": 60.0, "material_markup": 0.15, "setup_fee_gbp": 25.0, "vat_rate": 0.20}
    hundred_out, _ = engine_guard.parse_email_rates_local(
        "100% material markup, £57.50/hr, 20% VAT", defaults,
    )
    assert Decimal(str(hundred_out["material_markup"])) == Decimal("1.0"), (
        f"100% material markup corrupted (expected 1.0): {hundred_out}"
    )


def test_s05a_parse_email_rates_local_oob_125_markup_and_100_vat_not_truncated():
    defaults = {"hourly_rate": 60.0, "material_markup": 0.15, "setup_fee_gbp": 25.0, "vat_rate": 0.20}
    oob_markup, no_hint_m = engine_guard.parse_email_rates_local(
        "125% material markup, £57.50/hr", defaults,
    )
    assert Decimal(str(oob_markup["material_markup"])) != Decimal("0.25"), (
        f"125% markup silently truncated to 25%: {oob_markup}"
    )
    assert no_hint_m is False

    oob_vat, no_hint_v = engine_guard.parse_email_rates_local("100% VAT, £57.50/hr", defaults)
    assert Decimal(str(oob_vat["vat_rate"])) != Decimal("0.0"), (
        f"100% VAT silently truncated to 0%: {oob_vat}"
    )
    assert no_hint_v is False


def test_s05b_calculate_quote_and_ready_xlsx_exact_decimal_boundaries(tmp_path):
    # 0% markup + £57.50/hr + 1 min multiply-before-divide (1 * 57.50 / 60 = 0.95833 -> £0.96)
    q0 = calculate_quote({
        "rates": {"labour_rate_gbp": "57.50", "material_markup": "0", "vat_rate": "0.20", "site_fee_gbp": "0.00"},
        "vat_treatment": "standard",
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 1,
            "materials": [{"part_code": "SEAL_INTUM", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "10.01"}],
        }],
    })
    assert q0["status"] == "REQUOTE_READY"
    assert q0["labour_gbp"] == "0.96"
    assert q0["material_base_gbp"] == "10.01"
    assert q0["material_markup_gbp"] == "0.00"
    assert q0["material_total_gbp"] == "10.01"
    assert q0["net_total_gbp"] == "10.97"
    assert q0["vat_gbp"] == "2.19"
    assert q0["gross_gbp"] == "13.16"

    # £0.01 half-penny ROUND_HALF_UP boundary: £0.05 * 10% = £0.005 -> £0.01
    q_half = calculate_quote({
        "rates": {"labour_rate_gbp": "1.50", "material_markup": "0.10", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "vat_treatment": "standard",
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 1,  # 1 * 1.50 / 60 = 0.025 -> £0.03
            "materials": [{"part_code": "SCREW_PK", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "0.05"}],
        }],
    })
    assert q_half["labour_gbp"] == "0.03"
    assert q_half["material_markup_gbp"] == "0.01"

    # 100% markup (1.0) in calculate_quote AND READY XLSX (must NOT treat "1.0" as 1%!)
    q100 = calculate_quote({
        "rates": {"labour_rate_gbp": "57.50", "material_markup": "1.0", "vat_rate": "0.20", "site_fee_gbp": "0.00"},
        "vat_treatment": "standard",
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 3,  # 3 * 57.50 / 60 = 2.875 -> £2.88
            "materials": [{"part_code": "HINGE_GD13", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "10.01"}],
        }],
    })
    assert q100["status"] == "REQUOTE_READY"
    assert q100["labour_gbp"] == "2.88"
    assert q100["material_markup_gbp"] == "10.01"
    assert q100["material_total_gbp"] == "20.02"
    assert q100["net_total_gbp"] == "22.90"
    assert q100["vat_gbp"] == "4.58"
    assert q100["gross_gbp"] == "27.48"

    # READY XLSX parity using quote_totals directly (also guards missing hourly_rate_gbp / unit_labour_mins)
    xlsx_path = tmp_path / "boundary_100pct.xlsx"
    b_info = {
        "job_id": "fd_s05_100",
        "release_state": "READY",
        "client_company": "Boundary Trust",
        "contractor_company": "Boundary Fire Ltd",
        "building_name": "Pennine House, Leeds, LS1 1AA",
        "survey_date": "10 May 2026",
        "jurisdiction": "England & Wales",
        "hourly_rate": "57.50",
        "material_markup": "1.0",
        "site_fee": "0.00",
        "vat_rate": "0.20",
        "vat_treatment": "standard",
        "all_status_records": [{
            "door_uid": "D-001", "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S",
            "status": "fail", "original_status": "fail",
            "finding_verbatim": "Worn hinge", "actions_verbatim": "Replace 1x hinge",
            "labour_mins": 3, "source_page": 1,
        }],
        "preserve_record_order": True,
        "quote_totals": {
            **q100,
            "material_lines": [
                {**q100["material_lines"][0], "unit_labour_mins": 3, "description": "Grade 13 Hinge"}
            ],
        },
    }
    generate_client_tender_schedule(b_info, str(xlsx_path))
    wb = openpyxl.load_workbook(str(xlsx_path), data_only=True)
    try:
        cs = wb["Commercial_Summary"]
        assert Decimal(str(cs["B22"].value)) == Decimal("100")
        assert Decimal(str(cs["B27"].value)) == Decimal("10.01")
        assert Decimal(str(cs["B30"].value)) == Decimal("2.88")
        assert Decimal(str(cs["B32"].value)) == Decimal("22.90")
        assert Decimal(str(cs["B33"].value)) == Decimal("4.58")
        assert Decimal(str(cs["B34"].value)) == Decimal("27.48")
    finally:
        wb.close()


def test_s05c_discount_and_negative_line_email_triggers_hold():
    email_text = (
        "Hi Team,\n"
        "Apply -1x Goodwill discount -£50.00 and less 5% trade discount on total.\n"
    )
    defaults = {"hourly_rate": 57.50, "material_markup": 0.10, "setup_fee_gbp": 0.0, "vat_rate": 0.20}
    parsed, no_hint = engine_guard.parse_email_rates_local(email_text, defaults)
    assert no_hint is False
    flags = parsed.get("_anomalies") or parsed.get("_commercial_flags") or []
    assert flags, f"Expected discount/negative-line anomaly flag, got: {parsed}"

    job = main.ProcessJobRequest(
        job_id="fd_s05_disc",
        customer_id="00000000-0000-4000-8000-000000000005",
        hourly_rate="57.50",
        material_markup="0.10",
        site_fee="0.0",
        vat_rate="0.20",
        email_text=email_text,
    )
    applied, warnings = asyncio.run(
        main.extract_commercial_from_email(None, job, confirmed_profile=defaults)
    )
    assert applied["email_rate_mismatch"] is True, f"Discount email must trigger mismatch/HOLD: {applied}"
    assert warnings, "Expected warning for unmodelled discount/negative line"

    # Also verify negative discount line inside calculate_quote fails closed (never REQUOTE_READY negative total)
    bad_q = calculate_quote({
        "rates": {"labour_rate_gbp": "57.50", "material_markup": "0.10", "vat_rate": "0.20"},
        "vat_treatment": "standard",
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 30,
            "materials": [{"part_code": "DISC", "qty": -1, "unit_cost_gbp": "-50.00"}],
        }],
    })
    assert bad_q["status"] != "REQUOTE_READY"


def test_s05d_standard_vat_with_cis_mentioned_never_emits_contradictory_drc_text(tmp_path):
    quote = calculate_quote({
        "rates": {"labour_rate_gbp": "57.50", "material_markup": "0.10", "vat_rate": "0.20", "site_fee_gbp": "CONFIRMED_ZERO"},
        "vat_treatment": "standard",
        "cis_mentioned": True,
        "doors": [{
            "door_id": "FD-01",
            "labour_mins": 60,
            "materials": [{"part_code": "CLOSER_OH_EN3", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "40.00"}],
        }],
    })
    assert Decimal(quote["vat_gbp"]) > Decimal("0.00")
    notice = str(quote.get("cis_drc_notice") or "")
    assert "no vat is charged" not in notice.lower(), (
        f"Contradictory DRC notice emitted alongside charged VAT £{quote['vat_gbp']}: {notice!r}"
    )

    xlsx_path = tmp_path / "std_cis.xlsx"
    generate_client_tender_schedule(
        {
            "job_id": "fd_s05_cis",
            "release_state": "READY",
            "client_company": "CIS Test Trust",
            "contractor_company": "CIS Fire Ltd",
            "building_name": "Canal Mill, Manchester, M1 2AB",
            "hourly_rate": "57.50",
            "material_markup": "0.10",
            "site_fee": "0.00",
            "vat_rate": "0.20",
            "vat_treatment": "standard",
            "cis_mentioned": True,
            "all_status_records": [{
                "door_uid": "D-001", "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S",
                "status": "fail", "original_status": "fail",
                "finding_verbatim": "Damaged closer", "actions_verbatim": "Replace 1x closer",
                "labour_mins": 60, "source_page": 1,
            }],
            "preserve_record_order": True,
            "quote_totals": {
                **quote,
                "material_lines": [
                    {**quote["material_lines"][0], "unit_labour_mins": 60, "description": "Overhead closer"}
                ],
            },
        },
        str(xlsx_path),
    )
    assert "no vat is charged" not in _xlsx_all_text(xlsx_path).lower(), (
        "READY XLSX with standard 20% VAT + cis_mentioned=True emitted contradictory 'no VAT is charged' text"
    )


# ===========================================================================
# SCENARIO 6: NHS / care-home unlabelled PII minefield + _redact_ops_text()
# ===========================================================================

_NHS_PII_MINEFIELD = (
    "Tenant Jane Smith-Jones, resident Anne-Marie Brown, occupant Sean O'Connor, "
    "resident: José García. Call (0161) 496 0123 or 0161 / 496 / 0123 or 0044 161 496 0123. "
    "Email notes: s.oconnor@nhs-care-example.org.uk. NHS number: 485 777 3456. "
    "Flat 4B - uses CPAP and oxygen cylinder, epilepsy, diabetic, blind, deaf, PEEP required. "
    "Compliant with BS 5839 and EN 1154; 12mm gap recorded."
)
_PII_LEAK_TOKENS = (
    "Jane", "Smith-Jones", "Jones", "Anne-Marie", "Brown", "Sean", "O'Connor",
    "José", "García", "0161", "496", "0123", "s.oconnor@nhs-care-example.org.uk",
    "485 777 3456", "Flat 4B", "CPAP", "oxygen", "epilepsy", "diabetic",
    "blind", "deaf", "PEEP",
)
_TECH_KEEP_TOKENS = ("BS 5839", "EN 1154", "12mm gap")


def test_s06a_scrub_text_redacts_nhs_care_home_minefield_and_keeps_tech_terms():
    cleaned = scrub_text(_NHS_PII_MINEFIELD)
    leaked = [tok for tok in _PII_LEAK_TOKENS if tok.lower() in cleaned.lower()]
    assert not leaked, f"scrub_text leaked PII tokens {leaked} in: {cleaned!r}"
    for tech in _TECH_KEEP_TOKENS:
        assert tech in cleaned, f"Technical term {tech!r} wrongly stripped: {cleaned!r}"


def test_s06b_redact_ops_text_redacts_all_pii_and_secrets():
    fake_sb_token = "".join(("sb_", "secret_", "test", "token", "12345"))
    fake_nv_token = "".join(("nvapi-", "abcde", "fghij", "1234"))
    payload = f"{_NHS_PII_MINEFIELD} NINO AB123456C {fake_sb_token} {fake_nv_token}"
    cleaned = main._redact_ops_text(payload)
    leaked = [
        tok for tok in (*_PII_LEAK_TOKENS, "AB123456C", fake_sb_token, fake_nv_token)
        if tok.lower() in cleaned.lower()
    ]
    assert not leaked, f"_redact_ops_text leaked tokens {leaked} in: {cleaned!r}"


def test_s06c_end_to_end_hold_deliverables_zero_nhs_pii_leak(tmp_path):
    doors = [{
        "door_uid": "D-001",
        "door_id": "FD-01",
        "floor": "Flat 4B corridor",
        "rating": "FD30S",
        "status": "fail",
        "original_status": "fail",
        "finding_verbatim": _NHS_PII_MINEFIELD,
        "actions_verbatim": "Replace closer per EN 1154; contact s.oconnor@nhs-care-example.org.uk",
        "surveyor_notes": _NHS_PII_MINEFIELD,
        "is_unmapped": True,
        "source_page": 1,
    }]
    b_info = {
        "job_id": "fd_s06_nhs",
        "release_state": "QUOTE_BLOCKED",
        "contractor_company": "Care Safety Contractors Ltd",
        "client_company": "North NHS Trust",
        "building_name": "Meadow Ward — tenant Jane Smith-Jones (0161) 496 0123",
        "jurisdiction": "England & Wales",
        "all_status_records": doors,
        "preserve_record_order": True,
        "review_reasons": [f"Manual check for resident Anne-Marie Brown NHS 485 777 3456"],
    }
    xlsx_path = tmp_path / "nhs_hold.xlsx"
    pdf_path = tmp_path / "nhs_hold.pdf"
    generate_client_tender_schedule(b_info, str(xlsx_path))
    generate_client_tender_pack_pdf(b_info, str(pdf_path))
    email_draft = generate_plain_text_email_draft(b_info, xlsx_path.name, pdf_path.name)

    leaks: dict[str, list[str]] = {}
    for surface_name, text in (
        ("XLSX", _xlsx_all_text(xlsx_path)),
        ("PDF", _pdf_text(pdf_path)),
        ("EMAIL_DRAFT", email_draft),
    ):
        found = [tok for tok in _PII_LEAK_TOKENS if tok.lower() in text.lower()]
        if found:
            leaks[surface_name] = found
    assert not leaks, f"HOLD deliverables leaked PII: {leaks}"
    xlsx_txt = _xlsx_all_text(xlsx_path)
    for tech in _TECH_KEEP_TOKENS:
        assert tech in xlsx_txt, f"Technical term {tech!r} lost from XLSX"


# ===========================================================================
# SCENARIO 7: RAG / EICR non-standard statuses + ambiguous UK/US dates + negation
# ===========================================================================

_NON_STANDARD_STATUSES = [
    ("FD-01", "Red"),
    ("FD-02", "Amber"),
    ("FD-03", "Green"),
    ("FD-04", "C1"),
    ("FD-05", "C2"),
    ("FD-06", "Action Req"),
    ("FD-07", "Advisory"),
    ("FD-08", "Decommissioned"),
    ("FD-09", "NON-COMPLIANT"),
    ("FD-10", "NOT PASSED"),
    ("FD-11", "THRESHOLD"),
    ("FD-12", "HOLD-OPEN"),
    ("FD-13", "BYPASS"),
    ("FD-14", ""),
]


@pytest.mark.parametrize("fmt", ["csv", "xlsx", "pdf", "docx"])
def test_s07a_rag_eicr_negation_and_blank_statuses_fail_closed(fmt):
    rows = [["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"]]
    for did, st in _NON_STANDARD_STATUSES:
        rows.append([did, "Corridor", "FD30S", st, f"Recorded status {st or 'blank'}", "Inspect / review"])

    if fmt == "csv":
        parsed = parse_csv_bytes(_make_csv_bytes(rows))
    elif fmt == "xlsx":
        parsed = parse_xlsx_bytes(_make_xlsx_bytes({"Survey": rows}))
    elif fmt == "pdf":
        parsed = parse_pdf_bytes(_make_multipage_pdf_bytes([(["RAG / EICR Survey"], rows)]))
    else:
        parsed = parse_docx_bytes(_make_docx_bytes(["RAG / EICR Survey"], rows))

    assert parsed["needs_review"] is True, f"{fmt}: non-standard statuses must force needs_review=True"
    assert parsed["release_state"] == "HOLD_TIER_B_MANUAL", f"{fmt}: expected HOLD_TIER_B_MANUAL"
    by_id = {d["door_id"]: d for d in parsed["doors"]}
    assert len(by_id) == len(_NON_STANDARD_STATUSES), (
        f"{fmt}: expected all {len(_NON_STANDARD_STATUSES)} doors preserved, got {len(by_id)}"
    )
    # Negations & substring traps MUST NEVER become "pass"; THRESHOLD/HOLD-OPEN/BYPASS MUST NEVER be "excluded"
    for did in ("FD-09", "FD-10", "FD-11", "FD-12", "FD-13"):
        assert by_id[did]["status"] != "pass", f"{fmt}: {did} wrongly classified as PASS: {by_id[did]}"
    for did in ("FD-11", "FD-12", "FD-13"):
        assert by_id[did]["status"] != "excluded", f"{fmt}: {did} wrongly classified as EXCLUDED: {by_id[did]}"
    # Unknown RAG/EICR/blank statuses must never silently become "pass" or "excluded"
    for did in ("FD-01", "FD-02", "FD-03", "FD-04", "FD-05", "FD-06", "FD-07", "FD-08", "FD-14"):
        assert by_id[did]["status"] not in ("pass", "excluded"), (
            f"{fmt}: {did} misclassified as {by_id[did]['status']}: {by_id[did]}"
        )


def test_s07b_blank_and_unknown_status_preserved_as_unknown_in_processor():
    raw_doors = [
        {"door_id": "FD-01", "status": "", "rating": "FD30S", "findings": "Blank status", "required_works": "Check"},
        {"door_id": "FD-02", "status": "Decommissioned", "rating": "FD30S", "findings": "Check tag", "required_works": "Verify"},
        {"door_id": "FD-03", "status": "Advisory", "rating": "FD30S", "findings": "Minor wear", "required_works": "Monitor"},
    ]
    failed, passed, no_acc, not_insp, excluded, warnings = main.process_extracted_doors(raw_doors)
    assert not passed and not excluded and not no_acc and not not_insp
    assert len(failed) == 3
    for door in failed:
        assert door["status"] == "unknown", (
            f"Door {door['door_id']} status was silently coerced to {door['status']!r} instead of 'unknown'"
        )
    assert len(warnings) >= 3


@pytest.mark.parametrize("date_str,expect_hold", [
    ("04/05/2026", True),    # ambiguous UK DD/MM vs US MM/DD
    ("14-May-26", False),    # unambiguous text date
    ("2026.05.04", False),   # unambiguous Y.M.D
    ("Feb 30 2026", True),   # impossible calendar date
    ("", False),             # missing date -> Not stated (not fabricated run date)
])
def test_s07c_ambiguous_and_invalid_survey_dates(date_str, expect_hold):
    header_lines = ["Fire Door Inspection Report", "Site: Date Check House, York, YO1 1AA"]
    if date_str:
        header_lines.append(f"Survey Date: {date_str}")
    pdf_bytes = _make_multipage_pdf_bytes([(
        header_lines,
        [
            ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
            ["FD-01", "Lobby", "FD30S", "Pass", "No defects", "None"],
        ],
    )])
    parsed = parse_pdf_bytes(pdf_bytes)
    assert len(parsed["doors"]) == 1
    if expect_hold:
        assert parsed["needs_review"] is True, (
            f"Date {date_str!r} must trigger HOLD/review, got {parsed}"
        )
        assert parsed["release_state"] == "HOLD_TIER_B_MANUAL"
    elif not date_str:
        assert not parsed.get("survey_date"), f"Missing date should remain empty, got {parsed.get('survey_date')!r}"


def test_s07d_pass_status_defect_contradiction_on_non_compliant_gap():
    assert has_pass_status_defect_contradiction("8mm top gap - non-compliant") is True
    assert has_pass_status_defect_contradiction("8mm top gap - not compliant") is True

    csv_bytes = _make_csv_bytes([
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Lobby", "FD30S", "Pass", "8mm top gap - non-compliant", "None"],
    ])
    parsed = parse_csv_bytes(csv_bytes)
    assert parsed["doors"][0].get("_review_reason") == "PASS_STATUS_DEFECT_CONTRADICTION"

    failed, passed, _na, _ni, _ex, warnings = main.process_extracted_doors(parsed["doors"])
    assert len(failed) == 1 and not passed
    assert failed[0]["pass_defect_contradiction"] is True
    assert any("PASS_STATUS_DEFECT_CONTRADICTION" in w for w in warnings)


@pytest.mark.parametrize("fmt", ["pdf", "docx"])
def test_s07e_pdf_docx_negation_and_substring_status_tokens(fmt):
    rows = [
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-09", "Corridor", "FD30S", "NON-COMPLIANT", "Failed gap", "Review"],
        ["FD-10", "Corridor", "FD30S", "NOT PASSED", "Failed latch", "Review"],
        ["FD-11", "Corridor", "FD30S", "THRESHOLD", "High gap", "Review"],
        ["FD-12", "Corridor", "FD30S", "HOLD-OPEN", "Device faulty", "Review"],
        ["FD-13", "Corridor", "FD30S", "BYPASS", "Check frame", "Review"],
    ]
    parsed = (
        parse_pdf_bytes(_make_multipage_pdf_bytes([(["Negation Status Check"], rows)]))
        if fmt == "pdf"
        else parse_docx_bytes(_make_docx_bytes(["Negation Status Check"], rows))
    )
    by_id = {d["door_id"]: d for d in parsed["doors"]}
    assert len(by_id) == 5, f"{fmt}: dropped rows: {by_id}"
    misclassified = {
        did: by_id[did]["status"]
        for did in ("FD-09", "FD-10", "FD-11", "FD-12", "FD-13")
        if by_id[did]["status"] in ("pass", "excluded")
    }
    assert not misclassified, f"{fmt}: misclassified negation/substring statuses: {misclassified}"


# ===========================================================================
# SCENARIO 8: Divergent mobile re-sync duplicates & active door exclusion traps
# ===========================================================================

def test_s08a_divergent_mobile_resync_duplicates_never_silently_dropped_or_merged():
    pdf_bytes = _make_multipage_pdf_bytes([
        (
            ["Mobile Survey Sync — Export 1"],
            [
                ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
                ["FD-07", "Stair A", "FD30S", "Pass", "No defects", "None"],
                ["FD-08", "Corridor B", "FD30S", "Fail", "Loose hinge", "Tighten 3x hinges"],
            ],
        ),
        (
            ["Mobile Survey Sync — Export 2"],
            [
                ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
                ["FD-08", "Corridor B", "FD60S", "Fail", "Loose hinge", "Tighten 3x hinges"],
            ],
        ),
        (
            ["Mobile Survey Sync — Export 3"],
            [
                ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
                ["FD-07", "Stair A", "FD30S", "Fail", "Broken closer", "Replace 1x closer"],
            ],
        ),
    ])
    parsed = parse_pdf_bytes(pdf_bytes)
    assert len(parsed["doors"]) == 4, f"Expected all 4 re-sync records, got {len(parsed['doors'])}"
    failed, passed, _na, _ni, _ex, warnings = main.process_extracted_doors(parsed["doors"])
    assert any(d["door_id"] == "FD-07" and "broken closer" in d["defect"].lower() for d in failed), (
        "FD-07 Fail ('broken closer') on p.3 was silently dropped"
    )
    ratings_fd08 = {d["rating"].upper() for d in failed if d["door_id"] == "FD-08"}
    assert ratings_fd08 == {"FD30S", "FD60S"}, (
        f"FD-08 rating conflict silently collapsed to {ratings_fd08}"
    )
    assert any("FD-07" in w for w in warnings) and any("FD-08" in w for w in warnings)

    # Also test same-page (page=1, as in CSV/XLSX/DOCX) Pass-then-Fail collision
    same_page = [
        {"door_id": "FD-07", "floor": "Stair A", "rating": "FD30S", "status": "pass", "findings": "No defects", "required_works": "None", "page": 1},
        {"door_id": "FD-07", "floor": "Stair A", "rating": "FD30S", "status": "fail", "findings": "Broken closer", "required_works": "Replace 1x closer", "page": 1},
    ]
    sp_failed, _sp_passed, _na2, _ni2, _ex2, sp_warnings = main.process_extracted_doors(same_page)
    assert any(d["door_id"] == "FD-07" for d in sp_failed), (
        f"Same-page FD-07 FAIL silently dropped behind PASS! warnings={sp_warnings}"
    )


@pytest.mark.parametrize("findings", [
    "adjacent to decommissioned steel door",
    "timber FD30S, not a steel door",
    "previously on hold, now cleared",
    "hold key with caretaker",
])
def test_s08b_active_failed_timber_door_not_silently_excluded(findings):
    is_excl, _mixed = main.is_excluded_door("fail", findings, "replace closer")
    assert is_excl is False, f"Active failed timber door wrongly excluded for: {findings!r}"

    failed, _p, _na, _ni, excluded, _w = main.process_extracted_doors([{
        "door_id": "FD-10",
        "floor": "Corridor",
        "rating": "FD30S",
        "status": "fail",
        "findings": findings,
        "required_works": "replace closer",
        "page": 1,
    }])
    assert len(failed) == 1 and not excluded, (
        f"process_extracted_doors excluded active failed door: {findings!r}"
    )


# ===========================================================================
# SCENARIO 9: Wales / NI / Remote Scotland diacritics, postcodes & non-E&W
# ===========================================================================

def test_s09a_wales_ni_scotland_jersey_postcodes_and_slug():
    assert make_site_slug("Tŷ Llwyd, Abertawe, SA1 3QQ") not in ("", "Site")
    assert "SA1" not in make_site_slug("Tŷ Llwyd, Abertawe, SA1 3QQ")
    assert make_site_slug("Stornoway Centre, HS1 2AB") == "Stornoway_Centre"
    for pc in ("SA1 3QQ", "BT1 5GS", "GIR 0AA", "HS1 2AB", "JE2 3AB"):
        assert POSTCODE_RE.search(f"Site postcode {pc}"), f"Postcode regex missed {pc}"
        assert pc not in scrub_text(f"Site postcode {pc}"), f"scrub_text leaked postcode {pc}"


def test_s09b_welsh_diacritic_renders_in_pdf_without_missing_glyph_box(tmp_path):
    pdf_path = tmp_path / "ty_llwyd.pdf"
    b_info = {
        "job_id": "fd_s09_cymru",
        "release_state": "QUOTE_BLOCKED",
        "contractor_company": "Cymru Fire Ltd",
        "client_company": "Swansea Housing",
        "building_name": "Tŷ Llwyd, Abertawe, SA1 3QQ",
        "jurisdiction": "Wales",
        "all_status_records": [{
            "door_uid": "D-001", "door_id": "FD-01",
            "floor": "Llawr Gwaelod — Tŷ Llwyd", "rating": "FD30S",
            "status": "fail", "original_status": "fail",
            "finding_verbatim": "Closwr wedi torri", "actions_verbatim": "Replace 1x closer",
            "is_unmapped": True, "source_page": 1,
        }],
        "preserve_record_order": True,
    }
    generate_client_tender_pack_pdf(b_info, str(pdf_path))
    txt = _pdf_text(pdf_path)
    assert "■" not in txt, "Missing-glyph box '■' appeared in Welsh PDF"
    assert "Tŷ Llwyd" in txt, f"Welsh diacritic 'ŷ' lost in PDF extraction: {txt[:400]!r}"


@pytest.mark.parametrize("juris_input,postcode", [
    ("Scotland", "HS1 2AB"),
    ("Northern Ireland", "BT1 5GS"),
    ("Jersey", "JE2 3AB"),
])
def test_s09c_non_ew_and_unrecognized_jersey_jurisdiction_never_uses_bsa_2022(tmp_path, juris_input, postcode):
    detected = main.extract_jurisdiction(f"Jurisdiction: {juris_input}\nSite: Test Hub, {postcode}")
    assert detected != "England & Wales", (
        f"Jurisdiction {juris_input!r} silently defaulted to 'England & Wales'"
    )
    footer = stage1_boundary_text(detected)
    assert "Building Safety Act 2022" not in footer, (
        f"England-only BSA 2022 leaked into {detected!r} footer: {footer!r}"
    )

    pdf_path = tmp_path / f"juris_{re.sub(r'[^a-z]+', '_', juris_input.lower())}.pdf"
    generate_client_tender_pack_pdf(
        {
            "job_id": "fd_s09_jur",
            "release_state": "QUOTE_BLOCKED",
            "contractor_company": "Regional Fire Ltd",
            "client_company": "Regional Trust",
            "building_name": f"Regional Hub, {postcode}",
            "jurisdiction": detected,
            "all_status_records": [{
                "door_uid": "D-001", "door_id": "FD-01", "floor": "Ground", "rating": "FD30S",
                "status": "fail", "original_status": "fail",
                "finding_verbatim": "Closer damaged", "actions_verbatim": "Review closer",
                "is_unmapped": True, "source_page": 1,
            }],
            "preserve_record_order": True,
        },
        str(pdf_path),
    )
    assert "Building Safety Act 2022" not in _pdf_text(pdf_path)


# ===========================================================================
# SCENARIO 10: Mixed client-supply + vague/fractional units + doorset + damper
#              + dedicated Qty column
# ===========================================================================

def test_s10a_mixed_client_supply_and_vague_fractional_units_no_invented_qty():
    action = (
        "Client supplied 1x closer; contractor to supply and fit 2x hinges + "
        "1.5 packs intumescent strip + half pack smoke seal + approx 4 screws + "
        "TBC threshold plate + N/A glazing"
    )
    parsed = parse_csv_bytes(_make_csv_bytes([
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Reception", "FD30S", "Fail", "Mixed scope door", action],
    ]))
    assert len(parsed["doors"]) == 1
    mats = parsed["doors"][0]["materials"]
    assert mats, "Mixed scope materials were silently dropped"
    for m in mats:
        desc = str(m.get("part_needed") or m.get("custom_description") or "").lower()
        q = m.get("qty")
        if any(tok in desc for tok in ("1.5", "half pack", "approx", "tbc", "n/a")):
            assert q is None, f"Invented/corrupted qty {q!r} on vague/fractional clause: {m}"

    failed, _p, _na, _ni, _ex, _w = main.process_extracted_doors(parsed["doors"])
    assert len(failed) == 1
    assert failed[0]["is_unmapped"] is True
    assert failed[0].get("client_supplied") is not True, (
        "Mixed client+contractor supply door must not be marked purely client_supplied"
    )

    # Also test each vague/fractional unit individually so conflicting counts cannot mask regex bugs.
    vague_rows = [
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        ["FD-01", "Lobby", "FD30S", "Fail", "Seal worn", "1.5 packs intumescent strip"],
        ["FD-02", "Lobby", "FD30S", "Fail", "Seal worn", "half pack smoke seal"],
        ["FD-03", "Lobby", "FD30S", "Fail", "Loose plate", "approx 4 units screws"],
        ["FD-04", "Lobby", "FD30S", "Fail", "Threshold gap", "TBC threshold plate"],
        ["FD-05", "Lobby", "FD30S", "Fail", "Glazing ok", "N/A glazing"],
    ]
    vague_parsed = parse_csv_bytes(_make_csv_bytes(vague_rows))
    assert len(vague_parsed["doors"]) == 5
    bad_qtys = {
        d["door_id"]: d["materials"][0].get("qty")
        for d in vague_parsed["doors"]
        if d["materials"] and d["materials"][0].get("qty") is not None
    }
    assert not bad_qtys, f"Invented/corrupted quantities on vague/fractional clauses: {bad_qtys}"


def test_s10b_doorset_does_not_silently_drop_damper_or_unmapped_seal():
    raw_door = {
        "door_id": "FD-20",
        "floor": "Plant",
        "rating": "FD60S",
        "status": "fail",
        "findings": "Doorset + damper + specialist frame seal",
        "required_works": "Replace FD60S doorset, damper, and specialist frame seal",
        "materials": [
            {"part_code": "DOORSET_FD60S_SGL", "qty": 1, "part_needed": "FD60S Single Doorset"},
            {"part_code": "DAMPER_600X300_60", "qty": 1, "part_needed": "Fire Damper 600x300"},
            {"part_code": "UNMAPPED", "qty": None, "part_needed": "Specialist acoustic frame seal"},
        ],
        "page": 1,
    }
    items, _invalid_qty, _conflict = main.normalize_raw_materials(raw_door, False)
    codes = {i["part_code"] for i in items}
    assert "DOORSET_FD60S_SGL" in codes
    assert "DAMPER_600X300_60" in codes, f"Damper silently dropped alongside doorset: {items}"
    assert "UNMAPPED" in codes, f"UNMAPPED specialist seal silently dropped alongside doorset: {items}"

    failed, _p, _na, _ni, _ex, _w = main.process_extracted_doors([raw_door])
    assert len(failed) == 1
    assert failed[0]["is_unmapped"] is True


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_s10c_dedicated_qty_column_preserved(fmt):
    rows = [
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action", "Qty"],
        ["FD-01", "Corridor", "FD30S", "Fail", "Missing strip", "Intumescent strip", "3"],
    ]
    parsed = (
        parse_csv_bytes(_make_csv_bytes(rows))
        if fmt == "csv"
        else parse_xlsx_bytes(_make_xlsx_bytes({"Schedule": rows}))
    )
    assert len(parsed["doors"]) == 1
    mats = parsed["doors"][0]["materials"]
    assert mats and mats[0].get("qty") == 3, (
        f"{fmt}: dedicated Qty=3 column silently dropped: {mats}"
    )


def test_s10d_mixed_doorset_damper_qty_hold_pack_zero_currency_leak(tmp_path):
    doors = [
        {
            "door_uid": "D-001", "door_id": "FD-01", "floor": "Reception", "rating": "FD30S",
            "status": "fail", "original_status": "fail",
            "finding_verbatim": "Mixed client-supply + contractor-supply",
            "actions_verbatim": "1.5 packs intumescent strip; approx 4 screws; TBC threshold plate",
            "is_unmapped": True, "source_page": 1,
        },
        {
            "door_uid": "D-002", "door_id": "FD-20", "floor": "Plant", "rating": "FD60S",
            "status": "fail", "original_status": "fail",
            "finding_verbatim": "Doorset + damper + specialist seal (est £450)",
            "actions_verbatim": "DOORSET_FD60S_SGL + DAMPER_600X300_60 + UNMAPPED seal — Total Payable £999",
            "is_unmapped": True, "source_page": 1,
        },
    ]
    b_info = {
        "job_id": "fd_s10_hold",
        "release_state": "QUOTE_BLOCKED",
        "contractor_company": "Apex Fire Ltd",
        "client_company": "Midlands Estate",
        "building_name": "Forge House, Birmingham, B1 1AA",
        "jurisdiction": "England & Wales",
        "all_status_records": doors,
        "preserve_record_order": True,
        "review_reasons": ["Mixed client-supply, fractional qty, and unmapped specialist seal require QS review."],
    }
    xlsx_path = tmp_path / "s10_hold.xlsx"
    pdf_path = tmp_path / "s10_hold.pdf"
    generate_client_tender_schedule(b_info, str(xlsx_path))
    generate_client_tender_pack_pdf(b_info, str(pdf_path))
    email_draft = generate_plain_text_email_draft(b_info, xlsx_path.name, pdf_path.name)
    _assert_zero_hold_price_leak(xlsx_path, pdf_path, email_draft)

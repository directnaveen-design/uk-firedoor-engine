"""Deterministic seeded fuzzer + Hypothesis suite enforcing 5 unbreakable invariants.

Seeded matrix (default, ``FUZZ_SEED = 20261230``):
- 30 CSV, 30 XLSX, 30 Digital PDF, 30 DOCX = 120 randomized/mutated synthetic surveys.
- Complementary Hypothesis test (``derandomize=True, max_examples=50``).
- Targeted invariant tests for direct commercial/generator/parser boundaries
  (negative pack/qty/labour, hidden XLSX rows, unclosed CSV quotes, formula/currency
  injection on HOLD and READY workbooks, email rate boundary parsing, non-standard
  status misclassification, and bizarre quantity fabrication).

The 5 unbreakable invariants checked on every case:
(a) Zero unhandled exceptions / crashes (only explicit diagnostic ValueError from parsing).
(b) Zero silent door drops (raw unique doors == output doors OR explicit hold reason).
(c) Zero "£" / "Commercial Summary" / "Total Payable" leakage in HOLD / NO_REMEDIALS outputs.
(d) Zero PII leakage across all 5 egress surfaces (caplog, capsys, Sentry, redactors/email, XLSX/PDF).
(e) Zero Excel formula execution or literal leading "'" injection leaks on all 3 XLSX tabs.

Standalone summary CLI:
    python -m tests.fuzz.test_invariants
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import random
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape as xml_escape

import main
from app.engine.deterministic_parser import parse_source_bytes
from app.engine.validation_requote import calculate_quote
from app.security.pii_scrubber import (
    before_breadcrumb as pii_before_breadcrumb,
    before_send as pii_before_send,
)
from engine_guard import parse_email_rates_local
from generators import (
    generate_client_tender_pack_pdf,
    generate_client_tender_schedule,
    generate_plain_text_email_draft,
)

FUZZ_SEED = 20261230
_FAST_MODE = os.getenv("FDEST_FUZZ_FAST", "").strip() in {"1", "true", "yes"}
CASES_PER_FORMAT = 5 if _FAST_MODE else 30
HYPOTHESIS_MAX_EXAMPLES = 10 if _FAST_MODE else 50

# Register DejaVuSans once for realistic Unicode synthetic input PDFs.
_FONT_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
_INPUT_PDF_FONT = "Helvetica"
if (_FONT_DIR / "DejaVuSans.ttf").exists():
    try:
        if "FuzzDejaVu" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("FuzzDejaVu", str(_FONT_DIR / "DejaVuSans.ttf")))
        _INPUT_PDF_FONT = "FuzzDejaVu"
    except Exception:
        _INPUT_PDF_FONT = "Helvetica"

# Counters tracked across the seeded matrix for diagnostic reporting.
STATS: dict[str, int] = {
    "parsed_ok": 0,
    "fail_closed_rejected": 0,
    "crashed": 0,
    "invariant_failures": 0,
}

# Mutation pools matching the full required fuzz surface.
WEIRD_UNICODE = [
    "£",
    "–",
    "ŷ",
    "🔧",
    "\u200b",
    "\u200f",
    "é",
    "—",
]

BIZARRE_QUANTITIES = [
    "0",
    "-2",
    "1.5",
    "0.5",
    "999999",
    "2x/3x",
    "2-3 units",
    "approx 4",
    "half pack",
    "TBC",
    "N/A",
    "2x int. strp + 1 o/h clsr",
    "",
]

STANDARD_STATUSES = ["Pass", "Fail", "No Access", "Not Inspected"]
NON_STANDARD_STATUSES = [
    "Red",
    "Amber",
    "Green",
    "C1",
    "Action Req",
    "Advisory",
    "Decommissioned",
    "NON-COMPLIANT",
    "NOT PASSED",
    "THRESHOLD",
    "HOLD-OPEN",
    "BYPASS",
    "",
]

WEIRD_DATES = [
    "04/05/2026",
    "2026-05-04",
    "14-May-26",
    "Feb 30 2026",
    "",
]

ODD_POSTCODES = [
    "M14 5AB",
    "SA1 3QQ",
    "BT1 5GS",
    "GIR 0AA",
    "HS1 2AB",
]

PII_NAME_SAMPLES = [
    ("Tenant Jane Smith-Jones", "Smith-Jones"),
    ("Resident Anne-Marie Brown", "Anne-Marie Brown"),
    ("tenant Sean O'Connor", "O'Connor"),
    ("Resident: José García", "García"),
]

PII_PHONE_SAMPLES = [
    ("(0161) 496 0123", "(0161) 496 0123"),
    ("0161 / 496 / 0123", "0161 / 496 / 0123"),
    ("0044 161 496 0123", "496 0123"),
    ("07700 900777", "07700 900777"),
]

MEDICAL_KEYWORDS = [
    "dementia",
    "wheelchair",
    "CPAP",
    "epilepsy",
    "oxygen",
    "PEEP",
    "blind",
    "deaf",
    "diabetic",
]

FORMULA_AND_CURRENCY_PAYLOADS = [
    "=CMD|' /C calc'!A0",
    "=SUM(1,2) £500",
    '=HYPERLINK("http://evil")',
    "+1+1",
    "-2+3",
    "@SUM(1,1)",
    "\t=1+1",
    " =1+1",
    "\u200b=1+1",
    "Quote £450 Commercial Summary Total Payable £999",
]

# Explicit hold tokens that genuinely account for a door-count delta (unrelated
# warnings like PASS_STATUS_DEFECT_CONTRADICTION or addendum must NOT excuse drops).
_DROP_ACCOUNTING_TOKENS = (
    "hold_extraction_incomplete",
    "duplicate",
    "stacked_row_alignment_unsafe",
    "hidden_rows_skipped",
    "hidden row",
    "hidden worksheet",
    "csv_malformed_quoting",
    "unclosed quote",
    "malformed csv",
    "csv_ragged_rows",
    "ragged_row",
    "unparseable_door_row",
    "unparseable",
    "rejected_schedule_row",
    "unknown_status",
    "unsupported_status",
    "conflicting_survey_tabs",
    "overlapping",
    "declared door count",
    "zero_doors_diagnostic",
    "census",
    "missing door",
    "omitted",
    "skipped",
)

# Python internal parse-error messages that represent crashes, not fail-closed rejections.
_INTERNAL_CRASH_VALUE_ERROR_RE = re.compile(
    r"(?i)(?:invalid literal for int|could not convert string to float|"
    r"not enough values to unpack|too many values to unpack|"
    r"substring not found|list\.remove|is not in list|invalid literal for|"
    r"invalid format string|unterminated|conversion syntax)"
)

_ZERO_WIDTH_AND_SPACE = " \t\r\n\xa0\u200b\u200c\u200d\ufeff"


@dataclass
class FuzzCase:
    case_id: str
    fmt: str  # "csv" | "xlsx" | "pdf" | "docx"
    seed: int
    raw_bytes: bytes
    raw_unique_ids: set[str]
    hidden_row_ids: set[str]
    injected_unclosed_quote: bool
    injected_hidden_row: bool
    injected_uncached_formula: bool
    injected_dup_header: bool
    injected_blank_header: bool
    injected_ragged_row: bool
    injected_formula_payloads: list[str]
    pii_canaries: list[str]
    pii_blob: str
    metadata: dict[str, str]
    encoding: str = "utf-8"
    mutations: list[str] = field(default_factory=list)


def _norm_id(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).upper()


def _safe_encode_text(text: str, encoding: str) -> str:
    """Replace characters unrepresentable in CP1252/Latin-1 while keeping £/–/é."""
    if encoding in ("utf-8", "utf-8-sig"):
        return text
    return text.encode(encoding, errors="ignore").decode(encoding)


def _build_synthetic_rows(
    rng: random.Random,
    fmt: str,
    idx: int,
    *,
    force_all_pass: bool = False,
) -> tuple[
    list[str],
    list[list[str]],
    set[str],
    list[str],
    list[str],
    str,
    dict[str, str],
    dict[str, Any],
]:
    """Generate mutated headers, rows, metadata, PII canaries, and flags."""
    mutations: list[str] = []
    num_doors = rng.randint(3, 6)

    # Planted metadata (date, postcode, site/client/contractor with occasional injections/PII).
    survey_date = rng.choice(WEIRD_DATES)
    postcode = rng.choice(ODD_POSTCODES)
    meta_payload = rng.choice(FORMULA_AND_CURRENCY_PAYLOADS) if idx % 3 == 0 else ""
    building_name = f"Oakwood Block {idx}, {postcode}"
    client_company = "Harbour Housing Association"
    contractor_company = "Apex Fire Doors Ltd"
    if meta_payload:
        target = idx % 3
        if target == 0:
            building_name = f"{building_name} {meta_payload}"
        elif target == 1:
            client_company = f"{client_company} {meta_payload}"
        else:
            contractor_company = f"{contractor_company} {meta_payload}"
        mutations.append("meta_formula_currency_payload")

    # Select distinct PII canaries for this case.
    name_phrase, name_canary = rng.choice(PII_NAME_SAMPLES)
    phone_phrase, phone_canary = rng.choice(PII_PHONE_SAMPLES)
    med_kw = rng.choice(MEDICAL_KEYWORDS)
    email_canary = f"resident.fuzz{idx}@example.co.uk"
    nhs_digits = "485 777 3456"
    nhs_phrase = f"NHS {nhs_digits}"
    nino_canary = "AB123456C"
    flat_canary = f"Flat {90 + idx}Z"
    pii_note = (
        f"{name_phrase}, tel {phone_phrase}, {email_canary}, "
        f"{nhs_phrase}, NI {nino_canary}, {flat_canary} - {med_kw}"
    )
    pii_canaries = [
        name_canary,
        phone_canary,
        email_canary,
        nhs_digits,
        nino_canary,
        med_kw,
        flat_canary,
    ]

    # Pick unique Door IDs (mix standard FD-xx, hyphenated, and occasional Block A/B or formula ID).
    door_ids: list[str] = []
    block_pair_used = False
    if not force_all_pass and idx % 10 == 4:
        door_ids.extend(["FD-01 (Block A)", "FD-01 (Block B)"])
        block_pair_used = True
        mutations.append("multi_block_suffix_ids")
    while len(door_ids) < num_doors:
        n = len(door_ids) + 1
        if idx % 7 == 2 and n == 1:
            door_ids.append(f"FD-{n:02d}-01")
            mutations.append("multi_segment_id")
        elif idx % 7 == 5 and n == 1:
            door_ids.append(f"BLD1-FD-{n:03d}")
            mutations.append("bld_prefixed_id")
        elif not force_all_pass and idx % 15 == 6 and n == 2:
            door_ids.append("=1+1")
            mutations.append("formula_door_id")
        else:
            candidate = f"FD-{n + (10 if block_pair_used else 0):02d}"
            if candidate not in door_ids:
                door_ids.append(candidate)

    # Core headers with optional trailing spaces, duplicates, blank headers.
    base_headers = ["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions", "Source Page", "Surveyor Notes"]
    if rng.random() < 0.45:
        base_headers.append("Qty")
        mutations.append("dedicated_qty_col")
    if idx % 5 == 1:
        base_headers.append("Door Notes")
        base_headers.append("Status Notes")
        mutations.append("dup_prefix_headers")
    if idx % 5 == 2:
        base_headers.append("")
        mutations.append("blank_header")
    if rng.random() < 0.6:
        base_headers = [h + ("  " if h and rng.random() < 0.5 else "") for h in base_headers]
        mutations.append("trailing_spaces_headers")
    # Random column shuffling on majority of cases.
    if idx % 4 != 0:
        rng.shuffle(base_headers)
        mutations.append("shuffled_columns")

    injected_formulas: list[str] = []
    if meta_payload:
        injected_formulas.append(meta_payload)

    rows: list[list[str]] = []
    raw_unique_ids: set[str] = set()
    for r_i, did in enumerate(door_ids):
        raw_unique_ids.add(_norm_id(did))
        if force_all_pass:
            status = "Pass"
        elif r_i == 0:
            # Always include one standard row so parser doesn't trivially reject everything.
            status = rng.choice(["Fail", "Pass"])
        elif rng.random() < 0.45:
            status = rng.choice(NON_STANDARD_STATUSES)
            mutations.append("non_standard_status")
        else:
            status = rng.choice(STANDARD_STATUSES)

        uni = rng.choice(WEIRD_UNICODE) if rng.random() < 0.5 else ""
        if uni:
            mutations.append("weird_unicode")
        rating = rng.choice(["FD30S", "FD60S", "FD120", "FD30s", ""])
        floor = f"Level {r_i + 1} Corridor {uni}".strip()
        finding = "Damaged seal" if status.lower() in {"fail", "non-compliant", "not passed", "red", "c1"} else "Checked"
        qty_expr = rng.choice(BIZARRE_QUANTITIES) if status != "Pass" else ""
        if qty_expr:
            mutations.append("bizarre_qty")
        action = f"Fit {qty_expr} intumescent strip".strip() if qty_expr else "No remedial action recorded"
        source_page = str(r_i + 1)
        notes = pii_note if r_i == 0 else "BS 8214 check; 3mm gap compliant"

        # Inject formula/currency payloads into randomized cells.
        payload = FORMULA_AND_CURRENCY_PAYLOADS[(idx + r_i) % len(FORMULA_AND_CURRENCY_PAYLOADS)]
        if r_i == 0 or rng.random() < 0.5:
            slot = (idx + r_i) % 4
            if slot == 0:
                floor = f"{payload} {floor}"
            elif slot == 1:
                finding = payload
            elif slot == 2:
                action = payload
            else:
                source_page = payload if fmt in {"csv", "xlsx", "docx"} else f"1-{r_i + 2}"
            injected_formulas.append(payload)
            mutations.append("cell_formula_or_currency")

        # Also plant Pass-with-non-compliant-defect contradiction occasionally.
        if not force_all_pass and status == "Pass" and r_i == 1 and idx % 6 == 0:
            finding = "8mm top gap - non-compliant"
            mutations.append("pass_non_compliant_contradiction")

        row_map = {
            "door id": did,
            "location": floor,
            "fire rating": rating,
            "status": status,
            "defects": finding,
            "actions": action,
            "source page": source_page,
            "surveyor notes": notes,
            "qty": qty_expr,
            "door notes": f"Legacy ref {r_i + 1}",
            "status notes": rng.choice(["Reviewed", "Pending", "Advisory"]),
            "": f"UNMAPPED_BLANK_COL_DATA_{did}",
        }
        row = [row_map.get(h.strip().lower(), "") for h in base_headers]
        rows.append(row)

    flags = {
        "mutations": sorted(set(mutations)),
        "injected_dup_header": idx % 5 == 1,
        "injected_blank_header": idx % 5 == 2,
        "preamble_rows": rng.randint(1, 6) if idx % 3 != 0 else 0,
    }
    metadata = {
        "building_name": building_name,
        "client_company": client_company,
        "contractor_company": contractor_company,
        "survey_date": survey_date,
        "postcode": postcode,
    }
    return base_headers, rows, raw_unique_ids, injected_formulas, pii_canaries, pii_note, metadata, flags


def _render_csv_case(rng: random.Random, idx: int) -> FuzzCase:
    force_all_pass = (idx == 29)
    headers, rows, raw_ids, injected_formulas, canaries, pii_blob, meta, flags = _build_synthetic_rows(
        rng, "csv", idx, force_all_pass=force_all_pass
    )
    encoding = ["utf-8", "utf-8-sig", "cp1252", "latin-1"][idx % 4]
    delimiter = [",", ";", "\t", "|"][idx % 4]
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter)

    # Preamble rows (1-6)
    preamble_count = flags["preamble_rows"]
    if preamble_count:
        flags["mutations"].append("preamble_rows")
        writer.writerow([f"Client: {meta['client_company']}"])
        writer.writerow([f"Site: {meta['building_name']}"])
        for p_i in range(2, preamble_count):
            writer.writerow([f"Survey Date: {meta['survey_date']}" if p_i == 2 else f"Note {p_i}: Export"])

    writer.writerow(headers)
    ragged = (idx % 6 == 3)
    for r_i, row in enumerate(rows):
        if ragged and r_i == len(rows) - 1:
            writer.writerow(row + ["EXTRA_TRAILING_ACTION", "3"])
            flags["mutations"].append("ragged_extra_columns")
        else:
            writer.writerow(row)

    text = _safe_encode_text(buf.getvalue(), encoding)

    unclosed_quote = (idx % 5 == 0 and not force_all_pass)
    if unclosed_quote:
        # Break quoting on row 2 so naive csv.reader swallows subsequent rows.
        lines = text.splitlines()
        hdr_pos = preamble_count
        if len(lines) > hdr_pos + 2:
            lines[hdr_pos + 2] = lines[hdr_pos + 2].replace(delimiter, f'{delimiter}"unclosed ', 1)
            text = "\n".join(lines) + "\n"
            flags["mutations"].append("unclosed_csv_quote")

    raw_bytes = text.encode(encoding, errors="ignore")
    return FuzzCase(
        case_id=f"csv_{idx:02d}",
        fmt="csv",
        seed=FUZZ_SEED + idx,
        raw_bytes=raw_bytes,
        raw_unique_ids=raw_ids,
        hidden_row_ids=set(),
        injected_unclosed_quote=unclosed_quote,
        injected_hidden_row=False,
        injected_uncached_formula=False,
        injected_dup_header=flags["injected_dup_header"],
        injected_blank_header=flags["injected_blank_header"],
        injected_ragged_row=ragged,
        injected_formula_payloads=injected_formulas,
        pii_canaries=canaries,
        pii_blob=pii_blob,
        metadata=meta,
        encoding=encoding,
        mutations=flags["mutations"],
    )


def _render_xlsx_case(rng: random.Random, idx: int) -> FuzzCase:
    force_all_pass = (idx == 29)
    headers, rows, raw_ids, injected_formulas, canaries, pii_blob, meta, flags = _build_synthetic_rows(
        rng, "xlsx", idx, force_all_pass=force_all_pass
    )
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Door_Schedule"

    preamble_count = flags["preamble_rows"]
    cur_row = 1
    if preamble_count:
        flags["mutations"].append("preamble_rows")
        ws.cell(cur_row, 1, f"Client: {meta['client_company']}")
        cur_row += 1
        if cur_row <= preamble_count:
            ws.cell(cur_row, 1, f"Site: {meta['building_name']}")
            cur_row += 1
        while cur_row <= preamble_count:
            ws.cell(cur_row, 1, f"Survey Date: {meta['survey_date']}")
            cur_row += 1

    # Write headers (verbatim text).
    for c_i, h in enumerate(headers, start=1):
        ws.cell(cur_row, c_i, h)
    cur_row += 1

    hidden_row_ids: set[str] = set()
    injected_hidden = False
    injected_uncached = False
    ragged = (idx % 6 == 3)

    for r_i, row in enumerate(rows):
        for c_i, val in enumerate(row, start=1):
            cell = ws.cell(cur_row, c_i)
            # Store uncached Excel formula on selected cases to test data_only=True None fallback.
            if idx % 5 == 3 and r_i == 0 and headers[c_i - 1].strip().lower() == "status":
                cell.value = '=IF(1=1,"Fail","Pass")'
                injected_uncached = True
                flags["mutations"].append("uncached_xlsx_formula")
            else:
                cell.value = val
        if ragged and r_i == len(rows) - 1:
            ws.cell(cur_row, len(row) + 1, "EXTRA_XLSX_COL")
            flags["mutations"].append("ragged_extra_columns")
        if idx % 4 == 1 and r_i == len(rows) - 1 and not force_all_pass:
            ws.row_dimensions[cur_row].hidden = True
            did_idx = next((i for i, h in enumerate(headers) if h.strip().lower() == "door id"), 0)
            hidden_row_ids.add(_norm_id(row[did_idx]))
            injected_hidden = True
            flags["mutations"].append("hidden_xlsx_row")
        cur_row += 1

    # Add hidden worksheet on selected cases.
    if idx % 5 == 0 and not force_all_pass:
        ws_h = wb.create_sheet("Hidden_Filter")
        ws_h.sheet_state = "hidden"
        ws_h.append(["Door ID", "Status", "Defects"])
        ws_h.append(["FD-99", "Fail", "Hidden defect"])
        flags["mutations"].append("hidden_xlsx_sheet")

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return FuzzCase(
        case_id=f"xlsx_{idx:02d}",
        fmt="xlsx",
        seed=FUZZ_SEED + 1000 + idx,
        raw_bytes=buf.getvalue(),
        raw_unique_ids=raw_ids,
        hidden_row_ids=hidden_row_ids,
        injected_unclosed_quote=False,
        injected_hidden_row=injected_hidden,
        injected_uncached_formula=injected_uncached,
        injected_dup_header=flags["injected_dup_header"],
        injected_blank_header=flags["injected_blank_header"],
        injected_ragged_row=ragged,
        injected_formula_payloads=injected_formulas,
        pii_canaries=canaries,
        pii_blob=pii_blob,
        metadata=meta,
        mutations=flags["mutations"],
    )


def _render_pdf_case(rng: random.Random, idx: int) -> FuzzCase:
    force_all_pass = (idx == 29)
    headers, rows, raw_ids, injected_formulas, canaries, pii_blob, meta, flags = _build_synthetic_rows(
        rng, "pdf", idx, force_all_pass=force_all_pass
    )
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=20,
    )
    styles = getSampleStyleSheet()
    p_style = ParagraphStyle("FuzzP", parent=styles["Normal"], fontName=_INPUT_PDF_FONT, fontSize=7, leading=8.5)
    h_style = ParagraphStyle("FuzzH", parent=styles["Normal"], fontName=_INPUT_PDF_FONT, fontSize=7, leading=8.5, textColor=colors.white)

    story: list[Any] = []
    # Preamble text lines (metadata + optional weird unicode / addendum).
    preamble_lines = [
        f"Client / End-User: {meta['client_company']}",
        f"Contractor: {meta['contractor_company']}",
        f"Site Address: {meta['building_name']}",
        f"Inspection Date: {meta['survey_date']}",
        "Standard: BS 8214:2026",
    ]
    for line in preamble_lines[: max(2, flags["preamble_rows"])]:
        # Remove control chars ReportLab XML parser rejects, keep Unicode.
        safe_line = line.replace("\t", " ")
        story.append(Paragraph(xml_escape(safe_line), p_style))
    story.append(Spacer(1, 6))

    tbl_data: list[list[Any]] = [[Paragraph(xml_escape(h.replace("\t", " ")), h_style) for h in headers]]
    for row in rows:
        tbl_data.append([Paragraph(xml_escape(str(v).replace("\t", " ")), p_style) for v in row])

    avail_w = landscape(A4)[0] - 40
    col_w = avail_w / max(1, len(headers))
    tbl = Table(tbl_data, colWidths=[col_w] * len(headers), repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B365D")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.append(tbl)
    doc.build(story)

    return FuzzCase(
        case_id=f"pdf_{idx:02d}",
        fmt="pdf",
        seed=FUZZ_SEED + 2000 + idx,
        raw_bytes=buf.getvalue(),
        raw_unique_ids=raw_ids,
        hidden_row_ids=set(),
        injected_unclosed_quote=False,
        injected_hidden_row=False,
        injected_uncached_formula=False,
        injected_dup_header=flags["injected_dup_header"],
        injected_blank_header=flags["injected_blank_header"],
        injected_ragged_row=False,
        injected_formula_payloads=injected_formulas,
        pii_canaries=canaries,
        pii_blob=pii_blob,
        metadata=meta,
        mutations=flags["mutations"],
    )


def _xml_safe(s: str) -> str:
    # Strip illegal XML 1.0 control chars while preserving \t, \n, \r and Unicode.
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(s))
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _render_docx_case(rng: random.Random, idx: int) -> FuzzCase:
    force_all_pass = (idx == 29)
    headers, rows, raw_ids, injected_formulas, canaries, pii_blob, meta, flags = _build_synthetic_rows(
        rng, "docx", idx, force_all_pass=force_all_pass
    )
    paragraphs = [
        f"Client / End-User: {meta['client_company']}",
        f"Contractor: {meta['contractor_company']}",
        f"Site Address: {meta['building_name']}",
        f"Inspection Date: {meta['survey_date']}",
        "Standard: BS 8214:2026",
    ]
    if idx % 6 == 0:
        paragraphs.append(f"Addendum A{idx}: check {pii_blob}")
        flags["mutations"].append("docx_addendum_with_pii")

    p_xml = "".join(f"<w:p><w:r><w:t>{_xml_safe(p)}</w:t></w:r></w:p>" for p in paragraphs)
    hdr_xml = "".join(f"<w:tc><w:p><w:r><w:t>{_xml_safe(h)}</w:t></w:r></w:p></w:tc>" for h in headers)
    tr_xml = f"<w:tr>{hdr_xml}</w:tr>"

    use_stacked_docx = (idx % 4 == 1 and not force_all_pass)
    if use_stacked_docx:
        # Stack 2 Door IDs inside a single DOCX cell using <w:br/> / stacked <w:p> to stress parser.
        flags["mutations"].append("docx_stacked_br_and_p")
        did_idx = next((i for i, h in enumerate(headers) if h.strip().lower() == "door id"), 0)
        extra_id = "FD-88"
        raw_ids.add(_norm_id(extra_id))
        for r_i, row in enumerate(rows):
            cells = []
            for c_i, cell in enumerate(row):
                if r_i == 0 and c_i == did_idx:
                    # Mix <w:br/> and stacked <w:p>
                    if idx % 8 == 1:
                        cells.append(
                            f"<w:tc><w:p><w:r><w:t>{_xml_safe(cell)}</w:t><w:br/><w:t>{_xml_safe(extra_id)}</w:t></w:r></w:p></w:tc>"
                        )
                    else:
                        cells.append(
                            f"<w:tc><w:p><w:r><w:t>{_xml_safe(cell)}</w:t></w:r></w:p>"
                            f"<w:p><w:r><w:t>{_xml_safe(extra_id)}</w:t></w:r></w:p></w:tc>"
                        )
                else:
                    cells.append(f"<w:tc><w:p><w:r><w:t>{_xml_safe(cell)}</w:t></w:r></w:p></w:tc>")
            tr_xml += f"<w:tr>{''.join(cells)}</w:tr>"
    else:
        for row in rows:
            tc_xml = "".join(f"<w:tc><w:p><w:r><w:t>{_xml_safe(cell)}</w:t></w:r></w:p></w:tc>" for cell in row)
            tr_xml += f"<w:tr>{tc_xml}</w:tr>"

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}<w:tbl>{tr_xml}</w:tbl></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))

    return FuzzCase(
        case_id=f"docx_{idx:02d}",
        fmt="docx",
        seed=FUZZ_SEED + 3000 + idx,
        raw_bytes=buf.getvalue(),
        raw_unique_ids=raw_ids,
        hidden_row_ids=set(),
        injected_unclosed_quote=False,
        injected_hidden_row=False,
        injected_uncached_formula=False,
        injected_dup_header=flags["injected_dup_header"],
        injected_blank_header=flags["injected_blank_header"],
        injected_ragged_row=False,
        injected_formula_payloads=injected_formulas,
        pii_canaries=canaries,
        pii_blob=pii_blob,
        metadata=meta,
        mutations=flags["mutations"],
    )


def build_seeded_cases() -> list[FuzzCase]:
    rng = random.Random(FUZZ_SEED)
    cases: list[FuzzCase] = []
    for i in range(CASES_PER_FORMAT):
        cases.append(_render_csv_case(rng, i))
    for i in range(CASES_PER_FORMAT):
        cases.append(_render_xlsx_case(rng, i))
    for i in range(CASES_PER_FORMAT):
        cases.append(_render_pdf_case(rng, i))
    for i in range(CASES_PER_FORMAT):
        cases.append(_render_docx_case(rng, i))
    return cases


SEEDED_CASES = build_seeded_cases()


def _is_explicit_diagnostic_value_error(exc: BaseException) -> bool:
    if type(exc) is not ValueError:
        return False
    msg = str(exc).strip()
    if not msg:
        return False
    return _INTERNAL_CRASH_VALUE_ERROR_RE.search(msg) is None


def _check_xlsx_formula_and_quote_prefix(
    xlsx_path: Path,
    *,
    is_ready: bool,
) -> list[str]:
    """Invariant (e): zero formula execution or literal leading ' leaks across all 3 XLSX tabs."""
    errors: list[str] = []
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        expected_tabs = (
            ["Commercial_Summary", "Client_Tender_Schedule", "Remedial_Line_Items"]
            if is_ready
            else ["QS_Review_Summary", "Client_Tender_Schedule", "QS_Unpriced_Actions"]
        )
        if wb.sheetnames != expected_tabs:
            errors.append(f"Invariant(e) tab mismatch: got {wb.sheetnames}, expected {expected_tabs}")

        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    allowed_formula = False
                    if is_ready:
                        if ws.title == "Commercial_Summary" and cell.column == 2 and (
                            14 <= cell.row <= 19 or 26 <= cell.row <= 35
                        ):
                            allowed_formula = True
                        elif ws.title == "Remedial_Line_Items" and cell.row >= 2 and cell.column in (9, 12):
                            allowed_formula = True
                        elif ws.title == "Client_Tender_Schedule" and cell.row >= 2 and cell.column in (14, 15):
                            allowed_formula = True

                    if allowed_formula:
                        continue

                    if cell.data_type == "f":
                        errors.append(
                            f"Invariant(e) live formula leak at {ws.title}!{cell.coordinate}: {cell.value!r}"
                        )
                        continue

                    if isinstance(cell.value, str):
                        if cell.data_type != "s":
                            errors.append(
                                f"Invariant(e) non-'s' string cell at {ws.title}!{cell.coordinate}: "
                                f"data_type={cell.data_type!r} value={cell.value!r}"
                            )
                        if cell.value.startswith("'"):
                            errors.append(
                                f"Invariant(e) literal leading apostrophe at {ws.title}!{cell.coordinate}: {cell.value!r}"
                            )
                        stripped = cell.value.lstrip(_ZERO_WIDTH_AND_SPACE)
                        if stripped.startswith(("=", "+", "-", "@")) and cell.quotePrefix is not True:
                            errors.append(
                                f"Invariant(e) missing quotePrefix=True at {ws.title}!{cell.coordinate}: "
                                f"data_type={cell.data_type!r} quotePrefix={cell.quotePrefix!r} value={cell.value!r}"
                            )
    finally:
        wb.close()
    return errors


def _extract_all_xlsx_text(xlsx_path: Path) -> str:
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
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


def _check_hold_price_leakage(xlsx_text: str, pdf_text: str, email_text: str) -> list[str]:
    """Invariant (c): zero £, Commercial Summary, or Total Payable in HOLD / NO_REMEDIALS outputs."""
    errors: list[str] = []
    for surface_name, text in (
        ("XLSX", xlsx_text),
        ("PDF", pdf_text),
        ("EMAIL_DRAFT", email_text),
    ):
        if "£" in text:
            errors.append(f"Invariant(c) forbidden '£' leaked in HOLD/NO_REMEDIALS {surface_name}")
        low = text.lower()
        if "commercial summary" in low:
            errors.append(f"Invariant(c) forbidden 'Commercial Summary' leaked in HOLD/NO_REMEDIALS {surface_name}")
        if "total payable" in low:
            errors.append(f"Invariant(c) forbidden 'Total Payable' leaked in HOLD/NO_REMEDIALS {surface_name}")
    return errors


def _check_pii_leaks(surfaces: dict[str, str], canaries: list[str]) -> list[str]:
    """Invariant (d): zero planted PII canary tokens on any egress surface."""
    errors: list[str] = []
    for surface_name, content in surfaces.items():
        if not content:
            continue
        low = content.lower()
        for canary in canaries:
            if not canary:
                continue
            if canary.lower() in low:
                errors.append(f"Invariant(d) PII canary {canary!r} leaked in {surface_name}")
        if re.search(r"\[REDACTED_PHONE\]\s*0123", content):
            errors.append(f"Invariant(d) partial 0044 phone tail '0123' leaked in {surface_name}")
    return errors


def _evaluate_fuzz_case(
    case: FuzzCase,
    tmp_path: Path,
    *,
    caplog: pytest.LogCaptureFixture | None = None,
    capsys: pytest.CaptureFixture[str] | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> list[str]:
    """Run all 5 unbreakable invariants on one FuzzCase and return violation messages."""
    violations: list[str] = []
    captured_sentry_events: list[dict[str, Any]] = []
    captured_sentry_breadcrumbs: list[dict[str, Any]] = []

    mp = monkeypatch or pytest.MonkeyPatch()
    own_mp = monkeypatch is None
    try:
        # Spy on Sentry capture & breadcrumbs without emitting network calls.
        class _FakeScope:
            def __init__(self):
                self.tags: dict[str, str] = {}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def set_tag(self, k: str, v: str):
                self.tags[k] = v

        active_scope = _FakeScope()

        def _fake_capture_exc(exc):
            raw_event = {
                "message": str(exc),
                "tags": dict(active_scope.tags),
                "exception": {"values": [{"value": str(exc)}]},
            }
            scrubbed = pii_before_send(raw_event, None)
            if scrubbed is not None:
                captured_sentry_events.append(scrubbed)

        def _fake_add_crumb(**kw):
            scrubbed = pii_before_breadcrumb(kw, None)
            if scrubbed is not None:
                captured_sentry_breadcrumbs.append(scrubbed)

        mp.setattr(main, "SENTRY_DSN", "https://public@example.invalid/1")
        mp.setattr(main.sentry_sdk, "new_scope", lambda: active_scope)
        mp.setattr(main.sentry_sdk, "capture_exception", _fake_capture_exc)
        mp.setattr(main.sentry_sdk, "add_breadcrumb", _fake_add_crumb)

        # ---- Step 1: Parse source bytes (Invariant a) ----
        parsed: dict[str, Any] | None = None
        if caplog is not None:
            caplog.clear()
            caplog.set_level(logging.DEBUG)
        try:
            parsed = parse_source_bytes(case.raw_bytes, case.fmt)
        except Exception as exc:
            if _is_explicit_diagnostic_value_error(exc):
                STATS["fail_closed_rejected"] += 1
                # Still verify PII redaction surfaces on the exception text!
                err_summary = main.safe_error_summary(RuntimeError(f"{exc} | {case.pii_blob}"))
                main.sentry_capture_exception(RuntimeError(case.pii_blob), stage="fuzz_parse", tags={"detail": case.pii_blob})
                main.sentry_breadcrumb(case.pii_blob, data={"detail": case.pii_blob})
                surfaces = {
                    "safe_error_summary": err_summary,
                    "redact_sensitive": main.redact_sensitive(case.pii_blob),
                    "_redact_ops_text": main._redact_ops_text(case.pii_blob),
                    "sentry_events": str(captured_sentry_events),
                    "sentry_breadcrumbs": str(captured_sentry_breadcrumbs),
                }
                if caplog is not None:
                    surfaces["caplog"] = caplog.text
                if capsys is not None:
                    out = capsys.readouterr()
                    surfaces["capsys"] = out.out + "\n" + out.err
                violations.extend(_check_pii_leaks(surfaces, case.pii_canaries))
                return violations
            STATS["crashed"] += 1
            violations.append(
                f"Invariant(a) unhandled {type(exc).__name__} in parse_source_bytes({case.fmt}): {exc}"
            )
            return violations

        STATS["parsed_ok"] += 1

        # ---- Step 2: Process doors & scrub (mirroring main.py:3285-3330) ----
        try:
            raw_doors = parsed.get("doors") or []
            failed, passed, no_access, not_inspected, excluded, proc_warnings = main.process_extracted_doors(raw_doors)
            failed = main.scrub_pii(failed)
            passed = main.scrub_pii(passed)
            no_access = main.scrub_pii(no_access)
            not_inspected = main.scrub_pii(not_inspected)
            excluded = main.scrub_pii(excluded)
        except Exception as exc:
            STATS["crashed"] += 1
            violations.append(f"Invariant(a) unhandled {type(exc).__name__} in process_extracted_doors: {exc}")
            return violations

        all_status_records = failed + passed + no_access + not_inspected + excluded
        review_reasons = list(dict.fromkeys(
            list(parsed.get("_review_reasons") or parsed.get("reasons") or [])
            + list(proc_warnings or [])
        ))
        reasons_joined = " | ".join(str(r) for r in review_reasons).lower()

        # ---- Step 3: Invariant (b) — zero silent door drops ----
        out_unique_ids: set[str] = set()
        for rec in all_status_records:
            for key in ("door_id", "door_uid"):
                val = str(rec.get(key) or "").strip()
                if val:
                    out_unique_ids.add(_norm_id(val))

        missing_ids = {rid for rid in case.raw_unique_ids if rid not in out_unique_ids}
        has_drop_hold = any(tok in reasons_joined for tok in _DROP_ACCOUNTING_TOKENS)

        reasons_preview = review_reasons[:6]
        if missing_ids and not has_drop_hold:
            violations.append(
                f"Invariant(b) silent door drop: missing={sorted(missing_ids)} "
                f"(raw={len(case.raw_unique_ids)}, out_ids={sorted(out_unique_ids)}) "
                f"reasons={reasons_preview}"
            )
        if case.injected_hidden_row:
            if not (
                ("hidden" in reasons_joined and "row" in reasons_joined)
                or "hidden_rows_skipped" in reasons_joined
            ):
                violations.append(
                    f"Invariant(b) hidden XLSX row did not trigger explicit hidden-row HOLD: "
                    f"hidden_ids={sorted(case.hidden_row_ids)} reasons={reasons_preview}"
                )
        if case.injected_unclosed_quote:
            if not any(
                tok in reasons_joined
                for tok in ("csv_malformed_quoting", "unclosed quote", "malformed csv", "hold_extraction_incomplete", "quoting")
            ):
                violations.append(
                    f"Invariant(b) unclosed CSV quote parsed without explicit HOLD: "
                    f"raw={len(case.raw_unique_ids)} parsed={len(raw_doors)} reasons={reasons_preview}"
                )

        # ---- Step 4: Assemble b_info (mirroring main.py:3285-3308, 3553-3624) ----
        is_no_remedials = (
            len(failed) == 0
            and len(all_status_records) > 0
            and not review_reasons
            and not parsed.get("needs_review")
        )
        release_state = "NO_REMEDIALS_REQUIRED" if is_no_remedials else "QUOTE_BLOCKED"

        end_client = str(parsed.get("end_client_name") or "").strip() or case.metadata["client_company"]
        contractor = str(parsed.get("contractor_company") or "").strip() or case.metadata["contractor_company"]
        site_name = main.extract_building_name(
            parsed.get("site_name"),
            case.metadata["building_name"],
            f"Site: {case.metadata['building_name']}",
            document_site_address=parsed.get("site_address"),
        )
        jurisdiction = main.extract_jurisdiction("", document_jurisdiction=parsed.get("jurisdiction"))
        b_info: dict[str, Any] = {
            "job_id": f"fuzz_{case.case_id}",
            "release_state": release_state,
            "hold_no_rate": release_state != "NO_REMEDIALS_REQUIRED",
            "needs_review": release_state != "NO_REMEDIALS_REQUIRED",
            "_priced_pack": False,
            "client_company": end_client,
            "contractor_company": contractor,
            "building_name": site_name,
            "jurisdiction": jurisdiction,
            "survey_date": parsed.get("survey_date") or case.metadata["survey_date"] or "Not stated",
            "estimate_date": "30 Dec 2026",
            "survey_standard": parsed.get("survey_standard") or "BS 8214:2026",
            "estimate_reference_standard": "BS 8214:2026",
            "all_status_records": all_status_records,
            "passed_count": len(passed),
            "no_access_count": len(no_access),
            "not_inspected_count": len(not_inspected),
            "excluded_count": len(excluded),
            "review_reasons": review_reasons,
        }

        case_dir = tmp_path / case.case_id
        case_dir.mkdir(parents=True, exist_ok=True)
        xlsx_path = case_dir / f"{case.case_id}_QS_REVIEW_SCHEDULE_v1.xlsx"
        pdf_path = case_dir / f"{case.case_id}_QS_REVIEW_PACK_v1.pdf"

        # ---- Step 5: Generate XLSX, PDF, email draft & audit (Invariant a) ----
        try:
            generate_client_tender_schedule(b_info, str(xlsx_path))
            sha = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
            b_info["output_xlsx_sha256"] = sha
            b_info["output_sha256"] = sha
            generate_client_tender_pack_pdf(b_info, str(pdf_path))
            email_draft_plain = generate_plain_text_email_draft(b_info, xlsx_path.name, pdf_path.name)
            main.run_track1_client_output_audit(
                str(xlsx_path),
                str(pdf_path),
                b_info,
                failed,
                excluded,
                {},
                [f"{case.fmt}-fuzz"],
                1,
                0,
            )
        except Exception as exc:
            STATS["crashed"] += 1
            violations.append(f"Invariant(a) unhandled {type(exc).__name__} in deliverable generation/audit: {exc}")
            return violations

        # Extract rendered artifacts for invariants (c), (d), (e).
        xlsx_text = _extract_all_xlsx_text(xlsx_path)
        reader = PdfReader(str(pdf_path))
        pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)

        # ---- Invariant (c): zero £ / Commercial Summary / Total Payable ----
        violations.extend(_check_hold_price_leakage(xlsx_text, pdf_text, email_draft_plain))

        # ---- Invariant (d): zero PII leakage across ALL 5 egress surfaces ----
        err_summary = main.safe_error_summary(RuntimeError(case.pii_blob))
        main.sentry_capture_exception(RuntimeError(case.pii_blob), stage="fuzz_out", tags={"detail": case.pii_blob})
        main.sentry_breadcrumb(case.pii_blob, data={"note": case.pii_blob})

        surfaces = {
            "XLSX": xlsx_text,
            "PDF": pdf_text,
            "EMAIL_DRAFT": email_draft_plain,
            "safe_error_summary": err_summary,
            "redact_sensitive": main.redact_sensitive(case.pii_blob),
            "_redact_ops_text": main._redact_ops_text(case.pii_blob),
            "sentry_events": str(captured_sentry_events),
            "sentry_breadcrumbs": str(captured_sentry_breadcrumbs),
        }
        if caplog is not None:
            surfaces["caplog"] = caplog.text
        if capsys is not None:
            out = capsys.readouterr()
            surfaces["capsys"] = out.out + "\n" + out.err
        violations.extend(_check_pii_leaks(surfaces, case.pii_canaries))

        # ---- Invariant (e): zero formula execution / literal ' leaks ----
        violations.extend(_check_xlsx_formula_and_quote_prefix(xlsx_path, is_ready=False))

        return violations
    finally:
        if own_mp:
            mp.undo()


@pytest.mark.parametrize("case", SEEDED_CASES, ids=lambda c: c.case_id)
def test_seeded_survey_invariants(case: FuzzCase, tmp_path: Path, caplog, capsys, monkeypatch):
    """Enforce all 5 unbreakable invariants on every seeded CSV/XLSX/PDF/DOCX fuzz survey."""
    violations = _evaluate_fuzz_case(case, tmp_path, caplog=caplog, capsys=capsys, monkeypatch=monkeypatch)
    if violations:
        STATS["invariant_failures"] += 1
        summary = "\n  - ".join(violations)
        pytest.fail(
            f"[{case.case_id}] seed={case.seed} fmt={case.fmt} mutations={case.mutations}\n  - {summary}",
            pytrace=False,
        )


# ---- Complementary Hypothesis property-based test (derandomized, 50 examples) ----

_hy_format = st.sampled_from(["csv", "xlsx", "docx", "pdf"])
_hy_status = st.sampled_from(STANDARD_STATUSES + NON_STANDARD_STATUSES)
_hy_qty = st.sampled_from(BIZARRE_QUANTITIES)
_hy_payload = st.sampled_from(FORMULA_AND_CURRENCY_PAYLOADS + ["Corridor", "Lobby £250", "Plant Room"])
_hy_date = st.sampled_from(WEIRD_DATES)
_hy_postcode = st.sampled_from(ODD_POSTCODES)
_hy_med = st.sampled_from(MEDICAL_KEYWORDS)
_hy_name_pair = st.sampled_from(PII_NAME_SAMPLES)
_hy_phone_pair = st.sampled_from(PII_PHONE_SAMPLES)
_hy_encoding = st.sampled_from(["utf-8", "utf-8-sig", "cp1252", "latin-1"])


def _run_hypothesis_example(
    fmt: str,
    status_list: list[str],
    qty: str,
    payload: str,
    date_str: str,
    postcode: str,
    med_kw: str,
    name_pair: tuple[str, str],
    phone_pair: tuple[str, str],
    encoding: str,
    shuffle_cols: bool,
    dup_hdr: bool,
    tmp_dir: Path,
) -> list[str]:
    name_phrase, name_canary = name_pair
    phone_phrase, phone_canary = phone_pair
    email_canary = "hy.resident@example.co.uk"
    pii_blob = f"{name_phrase} {phone_phrase} {email_canary} Flat 77H - {med_kw}"
    canaries = [name_canary, phone_canary, email_canary, med_kw, "Flat 77H"]

    headers = ["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions", "Source Page", "Surveyor Notes"]
    if dup_hdr:
        headers.extend(["Door Notes", "Status Notes"])
    if shuffle_cols:
        rng = random.Random(len(status_list) * 97 + len(payload))
        rng.shuffle(headers)

    raw_ids: set[str] = set()
    rows: list[list[str]] = []
    for i, st_val in enumerate(status_list):
        did = f"FD-{i + 1:02d}"
        raw_ids.add(did)
        rmap = {
            "Door ID": did,
            "Location": f"{payload} Floor {i + 1}",
            "Fire Rating": "FD30S",
            "Status": st_val,
            "Defects": payload if i == 0 else "Seal defect",
            "Actions": f"Fit {qty} closer" if qty else "No action",
            "Source Page": str(i + 1) if i > 0 else "1-2",
            "Surveyor Notes": pii_blob if i == 0 else "BS 8214",
            "Door Notes": "Legacy note",
            "Status Notes": "Advisory",
        }
        rows.append([rmap[h] for h in headers])

    meta = {
        "building_name": f"Hypothesis Site, {postcode} {payload}",
        "client_company": "Hypo Housing",
        "contractor_company": f"Hypo Contractors {payload}",
        "survey_date": date_str,
        "postcode": postcode,
    }

    if fmt == "csv":
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(headers)
        w.writerows(rows)
        raw_bytes = _safe_encode_text(sio.getvalue(), encoding).encode(encoding, errors="ignore")
    elif fmt == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(headers)
        for r in rows:
            ws.append(r)
        b = io.BytesIO()
        wb.save(b)
        wb.close()
        raw_bytes = b.getvalue()
    elif fmt == "docx":
        p_xml = f"<w:p><w:r><w:t>{_xml_safe(meta['building_name'])}</w:t></w:r></w:p>"
        trs = "".join(
            "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{_xml_safe(c)}</w:t></w:r></w:p></w:tc>" for c in r) + "</w:tr>"
            for r in ([headers] + rows)
        )
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{p_xml}<w:tbl>{trs}</w:tbl></w:body></w:document>"
        )
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
            zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        raw_bytes = b.getvalue()
    else:
        b = io.BytesIO()
        doc = SimpleDocTemplate(b, pagesize=landscape(A4), leftMargin=20, rightMargin=20, topMargin=20, bottomMargin=20)
        st_n = ParagraphStyle("HP", fontName=_INPUT_PDF_FONT, fontSize=7, leading=8.5)
        avail_w = landscape(A4)[0] - 40
        tdata = [[Paragraph(xml_escape(str(c).replace("\t", " ")), st_n) for c in r] for r in ([headers] + rows)]
        t = Table(tdata, colWidths=[avail_w / len(headers)] * len(headers))
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.black)]))
        doc.build([Paragraph(xml_escape(f"Site: {meta['building_name']}"), st_n), Spacer(1, 4), t])
        raw_bytes = b.getvalue()

    case = FuzzCase(
        case_id=f"hy_{fmt}",
        fmt=fmt,
        seed=FUZZ_SEED,
        raw_bytes=raw_bytes,
        raw_unique_ids=raw_ids,
        hidden_row_ids=set(),
        injected_unclosed_quote=False,
        injected_hidden_row=False,
        injected_uncached_formula=False,
        injected_dup_header=dup_hdr,
        injected_blank_header=False,
        injected_ragged_row=False,
        injected_formula_payloads=[payload],
        pii_canaries=canaries,
        pii_blob=pii_blob,
        metadata=meta,
        encoding=encoding,
        mutations=["hypothesis"],
    )
    return _evaluate_fuzz_case(case, tmp_dir)


_HY_SETTINGS = settings(
    derandomize=True,
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_HY_KWARGS = {
    "fmt": _hy_format,
    "status_list": st.lists(_hy_status, min_size=2, max_size=4),
    "qty": _hy_qty,
    "payload": _hy_payload,
    "date_str": _hy_date,
    "postcode": _hy_postcode,
    "med_kw": _hy_med,
    "name_pair": _hy_name_pair,
    "phone_pair": _hy_phone_pair,
    "encoding": _hy_encoding,
    "shuffle_cols": st.booleans(),
    "dup_hdr": st.booleans(),
}


@_HY_SETTINGS
@given(**_HY_KWARGS)
def test_hypothesis_random_survey_invariants(
    fmt: str,
    status_list: list[str],
    qty: str,
    payload: str,
    date_str: str,
    postcode: str,
    med_kw: str,
    name_pair: tuple[str, str],
    phone_pair: tuple[str, str],
    encoding: str,
    shuffle_cols: bool,
    dup_hdr: bool,
    tmp_path_factory: pytest.TempPathFactory,
):
    """Complementary Hypothesis property test across all 4 formats and 5 invariants."""
    tmp_dir = tmp_path_factory.mktemp("hy_fuzz")
    violations = _run_hypothesis_example(
        fmt, status_list, qty, payload, date_str, postcode, med_kw,
        name_pair, phone_pair, encoding, shuffle_cols, dup_hdr, tmp_dir,
    )
    assert not violations, "\n  - ".join([f"Hypothesis {fmt} violated invariants:"] + violations)


# ---- Targeted direct invariant tests (catching exact boundary bugs guaranteed) ----

@pytest.mark.parametrize(
    "label,door_override,rate_override",
    [
        ("negative_pack_size_ceil", {"materials": [{"part_code": "H1", "qty": 2, "pack_rule": "CEIL_PACK", "pack_size": -3, "unit_cost_gbp": "10.00"}]}, {}),
        ("negative_mat_billing_qty", {"materials": [{"part_code": "H1", "qty": 2, "mat_billing_qty": -5, "unit_cost_gbp": "10.00"}]}, {}),
        ("negative_lab_install_qty", {"materials": [{"part_code": "H1", "qty": 2, "lab_install_qty": -2, "unit_cost_gbp": "10.00"}]}, {}),
        ("negative_labour_mins", {"labour_mins": -30, "materials": [{"part_code": "H1", "qty": 1, "unit_cost_gbp": "10.00"}]}, {}),
        ("bool_pack_size", {"materials": [{"part_code": "H1", "qty": 2, "pack_rule": "CEIL_PACK", "pack_size": True, "unit_cost_gbp": "10.00"}]}, {}),
        ("fractional_pack_size", {"materials": [{"part_code": "H1", "qty": 2, "pack_rule": "CEIL_PACK", "pack_size": 1.5, "unit_cost_gbp": "10.00"}]}, {}),
    ],
)
def test_targeted_calculate_quote_rejects_negative_and_invalid_numeric_inputs(label, door_override, rate_override):
    """calculate_quote must NEVER emit REQUOTE_READY or negative/zero pricing on negative/invalid quantities."""
    door = {"door_id": "FD-01", "labour_mins": 30, "materials": [{"part_code": "H1", "qty": 1, "unit_cost_gbp": "10.00"}]}
    door.update(door_override)
    rates = {"labour_rate_gbp": "50.00", "material_markup": "0.10", "vat_rate": "0.20", "site_fee_gbp": "0.00"}
    rates.update(rate_override)
    try:
        res = calculate_quote({"rates": rates, "vat_treatment": "standard", "doors": [door]})
    except ValueError:
        return  # Explicit fail-closed rejection is valid.
    assert res.get("status") != "REQUOTE_READY", f"[{label}] falsely returned REQUOTE_READY: {res}"
    if "gross_gbp" in res:
        assert Decimal(str(res["gross_gbp"])) >= Decimal("0.00"), f"[{label}] negative gross_gbp: {res}"


def test_targeted_apply_customer_rate_cards_rejects_negative_pack_size():
    """apply_customer_rate_cards must fail closed (HOLD/unmapped) when pack_size <= 0."""
    doors = [{"door_id": "FD-01", "materials": [{"part_code": "HINGE_PK3", "qty": 2}]}]
    rates = [{
        "customer_id": "cust-1",
        "active": True,
        "confirmed_at": "2026-12-01T00:00:00Z",
        "canonical_sku": "HINGE_PK3",
        "description": "Grade 13 Hinges",
        "unit_material_rate_gbp": "10.00",
        "labour_minutes": 15,
        "pack_rule": "CEIL_PACK",
        "pack_size": -3,
    }]
    outcome = main.apply_customer_rate_cards(doors, rates, "cust-1")
    assert outcome["ready"] is False, f"Negative pack_size yielded ready=True: {outcome}, door={doors[0]}"


@pytest.mark.parametrize("mode", ["HOLD", "READY", "NO_REMEDIALS_REQUIRED"])
def test_targeted_generator_formula_injection_and_currency_leakage(mode: str, tmp_path: Path):
    """Inject formula + currency payloads into door_id, source_page, floor, finding, action, and metadata."""
    doors = []
    for i, payload in enumerate(FORMULA_AND_CURRENCY_PAYLOADS, start=1):
        is_pass = (mode == "NO_REMEDIALS_REQUIRED")
        doors.append({
            "door_uid": f"UID-{i:03d}",
            "door_id": payload if i in (1, 2, 3) else f"FD-{i:02d}",
            "floor": payload,
            "rating": "FD30S",
            "status": "pass" if is_pass else "fail",
            "original_status": "pass" if is_pass else "fail",
            "finding_verbatim": payload,
            "actions_verbatim": payload,
            "source_page": payload if i in (1, 3) else ("1-2" if i == 4 else i),
        })

    b_info: dict[str, Any] = {
        "job_id": "fuzz_inj_direct",
        "release_state": mode,
        "client_company": "Client Quote £450 Commercial Summary Total Payable £999",
        "contractor_company": "Contractor £500 Total Payable",
        "building_name": "Site £750 Commercial Summary",
        "jurisdiction": "England & Wales",
        "survey_date": "14-May-26",
        "estimate_date": "30 Dec 2026",
        "survey_standard": "BS 8214:2026",
        "estimate_reference_standard": "BS 8214:2026",
        "all_status_records": doors,
        "preserve_record_order": True,
        "review_reasons": ["=SUM(1,2) £500 Commercial Summary Total Payable £999"] if mode == "HOLD" else [],
    }
    if mode == "READY":
        quote = calculate_quote({
            "rates": {"labour_rate_gbp": "60.00", "material_markup": "0.15", "vat_rate": "0.20", "site_fee_gbp": "0.00"},
            "vat_treatment": "standard",
            "doors": [{"door_id": d["door_id"], "labour_mins": 30, "materials": [{"part_code": "S1", "qty": 1, "pack_rule": "UNIT", "unit_cost_gbp": "10.00"}]} for d in doors],
        })
        items = [{
            "door_uid": d["door_uid"], "door_id": d["door_id"], "part_code": "S1",
            "description": "Seal", "unit": "Each", "pack_rule": "UNIT",
            "mat_billing_qty": 1, "unit_material_gbp": "10.00",
            "lab_install_qty": 1, "unit_labour_mins": 30,
        } for d in doors]
        b_info.update({
            "hourly_rate": "60.00",
            "material_markup": "0.15",
            "site_fee": "0.00",
            "vat_rate": "0.20",
            "vat_treatment": "standard",
            "quote_totals": {**quote, "material_lines": items},
        })

    xlsx_path = tmp_path / f"direct_{mode}.xlsx"
    pdf_path = tmp_path / f"direct_{mode}.pdf"
    generate_client_tender_schedule(b_info, str(xlsx_path))
    sha = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    b_info["output_xlsx_sha256"] = sha
    b_info["output_sha256"] = sha
    generate_client_tender_pack_pdf(b_info, str(pdf_path))
    email_text = generate_plain_text_email_draft(b_info, xlsx_path.name, pdf_path.name)

    violations = _check_xlsx_formula_and_quote_prefix(xlsx_path, is_ready=(mode == "READY"))
    if mode != "READY":
        xlsx_text = _extract_all_xlsx_text(xlsx_path)
        pdf_text = "\n".join(p.extract_text() or "" for p in PdfReader(str(pdf_path)).pages)
        violations.extend(_check_hold_price_leakage(xlsx_text, pdf_text, email_text))
    assert not violations, f"[direct {mode}]\n  - " + "\n  - ".join(violations)


def test_targeted_hidden_xlsx_row_triggers_explicit_hold():
    """Hidden XLSX row containing a failed door MUST trigger explicit HOLD reason."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions"])
    ws.append(["FD-01", "Lobby", "FD30S", "Pass", "OK", "None"])
    ws.append(["FD-02", "Corridor", "FD30S", "Fail", "Missing closer", "Fit 1x closer"])
    ws.row_dimensions[3].hidden = True
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    parsed = parse_source_bytes(buf.getvalue(), "xlsx")
    reasons = " | ".join(parsed.get("_review_reasons") or []).lower()
    assert ("hidden" in reasons and "row" in reasons) or "hidden_rows_skipped" in reasons, (
        f"Hidden XLSX row FD-02 silently dropped! parsed={parsed}"
    )


def test_targeted_unclosed_csv_quote_triggers_hold_or_error():
    """Unclosed CSV quote must NOT silently swallow FD-02/FD-03 with matching census."""
    bad_csv = (
        "Door ID,Location,Fire Rating,Status,Defects,Actions\n"
        'FD-01,Lobby,FD30S,Fail,"Unclosed quote,Fit 1x closer\n'
        "FD-02,Corridor,FD30S,Fail,Missing seal,Fit 2x seal\n"
        "FD-03,Stair,FD60S,Pass,OK,None\n"
    ).encode("utf-8")
    try:
        parsed = parse_source_bytes(bad_csv, "csv")
    except ValueError as exc:
        assert _is_explicit_diagnostic_value_error(exc), f"Non-diagnostic ValueError: {exc}"
        return
    reasons = " | ".join(parsed.get("_review_reasons") or []).lower()
    out_ids = {d["door_id"] for d in parsed.get("doors") or []}
    if {"FD-01", "FD-02", "FD-03"} - out_ids:
        assert any(
            tok in reasons
            for tok in ("csv_malformed_quoting", "unclosed quote", "malformed csv", "hold_extraction_incomplete", "quoting")
        ), f"Unclosed CSV quote silently swallowed doors {out_ids} with census={parsed.get('census')} reasons={reasons}"


@pytest.mark.parametrize(
    "email_text,expected_issue",
    [
        ("100% material markup, £57.50/hr, 20% VAT", "100%_markup_must_not_become_0"),
        ("125% markup, £60/hr, 20% VAT", "over_100%_markup_must_flag_hold"),
        ("100% vat, £60/hr, 10% markup", "100%_vat_must_not_become_0"),
        ("discount -£50.00, 15% markup", "discount_must_flag_hold"),
        ("hourly rate £9.50/hr", "out_of_range_rate_must_flag_hold"),
        ("hourly rate £57.505/hr", "over_2dp_rate_must_not_silently_truncate"),
    ],
)
def test_targeted_email_rate_boundaries_never_silently_corrupt(email_text: str, expected_issue: str):
    """Email commercial parser must not truncate 100%->0%, 57.505->57.5, or ignore discounts."""
    defaults = {"hourly_rate": 60.0, "material_markup": 0.15, "vat_rate": 0.20, "setup_fee_gbp": 0.0}
    parsed, _no_hint = parse_email_rates_local(email_text, defaults)
    flagged = bool(parsed.get("_anomalies")) or bool(parsed.get("_commercial_flags"))
    if expected_issue == "100%_markup_must_not_become_0":
        assert Decimal(str(parsed.get("material_markup"))) == Decimal("1.0"), (
            f"100% markup corrupted to {parsed.get('material_markup')}! parsed={parsed}"
        )
    elif expected_issue == "100%_vat_must_not_become_0":
        assert Decimal(str(parsed.get("vat_rate"))) != Decimal("0.0") or flagged, (
            f"100% VAT corrupted to 0.0 without anomaly flag! parsed={parsed}"
        )
    elif expected_issue == "over_100%_markup_must_flag_hold":
        assert Decimal(str(parsed.get("material_markup"))) != Decimal("0.25") and flagged, (
            f"125% markup truncated or unflagged! parsed={parsed}"
        )
    elif expected_issue == "over_2dp_rate_must_not_silently_truncate":
        assert Decimal(str(parsed.get("hourly_rate"))) != Decimal("57.5"), (
            f"£57.505/hr silently truncated to 57.5! parsed={parsed}"
        )
    else:
        assert flagged, f"[{expected_issue}] silently ignored without _anomalies/_commercial_flags: parsed={parsed}"


@pytest.mark.parametrize("bad_status", ["NON-COMPLIANT", "NOT COMPLIANT", "NOT PASSED", "UNPASSED", "BYPASS", "THRESHOLD", "HOLD-OPEN"])
def test_targeted_pdf_status_tokens_never_misclassify_pass_or_excluded(bad_status: str):
    """PDF status cell matching must never turn negated/unrelated words into PASS or EXCLUDED."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4))
    t = Table([
        ["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions"],
        ["FD-01", "Lobby", "FD30S", bad_status, "Checked", "Review"],
    ])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
    doc.build([t])
    try:
        parsed = parse_source_bytes(buf.getvalue(), "pdf")
    except ValueError as exc:
        assert _is_explicit_diagnostic_value_error(exc)
        return
    doors = parsed.get("doors") or []
    assert doors, f"Status {bad_status!r} silently dropped door FD-01! parsed={parsed}"
    st_val = str(doors[0].get("status") or "").lower()
    assert st_val != "pass", f"CRITICAL life-safety misclassification: {bad_status!r} parsed as 'pass'!"
    if bad_status in {"THRESHOLD", "HOLD-OPEN"}:
        assert st_val != "excluded", f"Door with status {bad_status!r} falsely excluded!"


@pytest.mark.parametrize(
    "qty_action",
    [
        "Fit -2x hinges",
        "Fit -2 units seal",
        "Fit 1.5 units intumescent strip",
        "Fit 0.5 pack smoke seal",
        "Fit approx 4 units screws",
        "Fit 2-3 units threshold plate",
        "Fit 2x/3x hinges",
        "Fit 2x int. strp + 1 o/h clsr",
    ],
)
def test_targeted_bizarre_qty_clauses_never_invent_positive_integer(qty_action: str):
    """Parser must not fabricate positive integer quantities from negative/decimal/range/multi-item text."""
    csv_bytes = (
        "Door ID,Location,Fire Rating,Status,Defects,Actions\n"
        f'FD-01,Lobby,FD30S,Fail,Defect,"{qty_action}"\n'
    ).encode("utf-8")
    parsed = parse_source_bytes(csv_bytes, "csv")
    mats = parsed["doors"][0].get("materials") or []
    invented = [m.get("qty") for m in mats if m.get("qty") is not None]
    assert not invented, f"Invented positive qty={invented} from ambiguous clause {qty_action!r}: mats={mats}"


def test_zero_residual_firedoor_temp_dirs():
    """Confirm zero firedoor_* temporary directories leak into the system tempdir."""
    leftover = list(Path(tempfile.gettempdir()).glob("firedoor_*"))
    assert leftover == [], f"Residual firedoor_* temp dirs found: {leftover}"


def _cli_main() -> int:
    """Standalone summary runner for QA gate integration."""
    STATS.update({"parsed_ok": 0, "fail_closed_rejected": 0, "crashed": 0, "invariant_failures": 0})
    seeded_pass = 0
    with tempfile.TemporaryDirectory(prefix="fdest_fuzz_cli_") as td:
        base = Path(td)
        for case in SEEDED_CASES:
            violations = _evaluate_fuzz_case(case, base)
            if not violations:
                seeded_pass += 1
            else:
                STATS["invariant_failures"] += 1
                print(f"FAIL [{case.case_id}]: {violations[0]}")
    total_seeded = len(SEEDED_CASES)
    hy_ok = True
    hy_examples_run = 0
    try:
        with tempfile.TemporaryDirectory(prefix="fdest_hy_cli_") as td:
            hy_base = Path(td)

            @_HY_SETTINGS
            @given(**_HY_KWARGS)
            def _run_hy(
                fmt, status_list, qty, payload, date_str, postcode, med_kw,
                name_pair, phone_pair, encoding, shuffle_cols, dup_hdr,
            ):
                nonlocal hy_examples_run
                hy_examples_run += 1
                run_dir = hy_base / f"ex_{hy_examples_run}"
                run_dir.mkdir(parents=True, exist_ok=True)
                violations = _run_hypothesis_example(
                    fmt, status_list, qty, payload, date_str, postcode, med_kw,
                    name_pair, phone_pair, encoding, shuffle_cols, dup_hdr, run_dir,
                )
                assert not violations, "\n  - ".join([f"Hypothesis {fmt} violated invariants:"] + violations)

            _run_hy()
    except BaseException as exc:
        hy_ok = False
        print(f"FAIL [hypothesis]: {type(exc).__name__}: {exc}")
    print(
        f"FUZZ_SUMMARY seed={FUZZ_SEED} seeded={seeded_pass}/{total_seeded} "
        f"hypothesis={'PASS' if hy_ok else 'FAIL'}({HYPOTHESIS_MAX_EXAMPLES}) "
        f"parsed_ok={STATS['parsed_ok']} fail_closed_rejected={STATS['fail_closed_rejected']} "
        f"crashed={STATS['crashed']} invariant_failures={STATS['invariant_failures']}"
    )
    return 0 if (seeded_pass == total_seeded and hy_ok) else 1


if __name__ == "__main__":
    sys.exit(_cli_main())

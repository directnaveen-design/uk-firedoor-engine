"""Part 4 — 4-Format Cross-Format Differential Test Suite (CSV, XLSX, Digital PDF, DOCX).

Renders identical canonical synthetic survey datasets into all four supported deterministic
formats (CSV, XLSX, Digital PDF, DOCX), executes every format through:
    parse_source_bytes(data, ext)
    -> main.process_extracted_doors(parsed["doors"])
    -> main.apply_customer_rate_cards(failed_doors, rate_rows, customer_id)
    -> build_canonical_snapshot(...)

and diffs all 6 format pairs (CSV/XLSX/PDF/DOCX) without masking mismatches.
"""
from __future__ import annotations

import copy
import csv
import difflib
import io
import itertools
import json
import zipfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import openpyxl
import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import main
from app.engine.deterministic_parser import parse_source_bytes

FORMATS: tuple[str, ...] = ("csv", "xlsx", "pdf", "docx")
FORMAT_PAIRS: tuple[tuple[str, str], ...] = tuple(itertools.combinations(FORMATS, 2))

SYNTHETIC_CUSTOMER_ID = "00000000-0000-4000-8000-00000000d1ff"

SYNTHETIC_RATE_CARD: list[dict[str, Any]] = [
    {
        "customer_id": SYNTHETIC_CUSTOMER_ID,
        "canonical_sku": "INTUM_15X4",
        "match_aliases": ["intumescent strip", "2x intumescent strip", "intumescent strips"],
        "description": "15x4mm intumescent fire & smoke strip",
        "unit": "Length",
        "unit_material_rate_gbp": "12.50",
        "labour_minutes": 20,
        "pack_rule": "EACH",
        "pack_size": 1,
        "active": True,
        "confirmed_at": "2026-12-15T09:00:00Z",
    },
    {
        "customer_id": SYNTHETIC_CUSTOMER_ID,
        "canonical_sku": "CLOSER_OH_EN3",
        "match_aliases": ["overhead closer", "1x overhead closer", "door closer"],
        "description": "EN3 overhead door closer",
        "unit": "Unit",
        "unit_material_rate_gbp": "48.00",
        "labour_minutes": 35,
        "pack_rule": "EACH",
        "pack_size": 1,
        "active": True,
        "confirmed_at": "2026-12-15T09:00:00Z",
    },
    {
        "customer_id": SYNTHETIC_CUSTOMER_ID,
        "canonical_sku": "SIGN_FD60_SHUT",
        "match_aliases": ["fire door keep shut sign", "1x fire door keep shut sign"],
        "description": "Fire Door Keep Shut rigid sign",
        "unit": "Unit",
        "unit_material_rate_gbp": "6.50",
        "labour_minutes": 10,
        "pack_rule": "EACH",
        "pack_size": 1,
        "active": True,
        "confirmed_at": "2026-12-15T09:00:00Z",
    },
    {
        "customer_id": SYNTHETIC_CUSTOMER_ID,
        "canonical_sku": "DROP_SEAL_930",
        "match_aliases": ["drop seal", "1x drop seal", "bottom drop seal"],
        "description": "930mm automatic drop-down seal",
        "unit": "Unit",
        "unit_material_rate_gbp": "32.00",
        "labour_minutes": 25,
        "pack_rule": "EACH",
        "pack_size": 1,
        "active": True,
        "confirmed_at": "2026-12-15T09:00:00Z",
    },
    {
        "customer_id": SYNTHETIC_CUSTOMER_ID,
        "canonical_sku": "HINGE_GD13",
        "match_aliases": ["grade 13 hinge", "3x grade 13 hinge", "grade 13 hinges"],
        "description": "Grade 13 fire-rated butt hinge",
        "unit": "Unit",
        "unit_material_rate_gbp": "7.25",
        "labour_minutes": 15,
        "pack_rule": "EACH",
        "pack_size": 1,
        "active": True,
        "confirmed_at": "2026-12-15T09:00:00Z",
    },
]

SYNTHETIC_DATASET: dict[str, Any] = {
    "name": "SYNTHETIC_DATASET",
    "metadata": {
        "end_client_name": "Oakfield Housing Trust",
        "contractor_company": "Meridian Fire Doors Ltd",
        "site_name": "Oakfield Court",
        "site_address": "Oakfield Court, 14 Station Road, Manchester, M14 5AB",
        "survey_date": "15 December 2026",
        "survey_standard": "BS 8214:2026",
        "jurisdiction": "England & Wales",
        "total_doors_declared": 10,
    },
    "preamble_lines": [
        "Client / End-User: Oakfield Housing Trust",
        "Inspecting Contractor: Meridian Fire Doors Ltd",
        "Project: Oakfield Court",
        "Site Address: Oakfield Court, 14 Station Road, Manchester, M14 5AB",
        "Inspection Date: 15 December 2026",
        "Reference Standard: BS 8214:2026",
        "Jurisdiction: England & Wales",
        "Total door records: 10",
    ],
    "headers": [
        "Door ID",
        "Location",
        "Leaf Count",
        "Fire Rating",
        "Status",
        "Findings",
        "Proposed Action",
    ],
    "rows": [
        [
            "FD-01",
            "Ground Floor Lobby",
            "1",
            "FD30S",
            "FAIL",
            "Intumescent strip damaged and closer leaking",
            "2x intumescent strip; 1x overhead closer",
        ],
        [
            "FD-02",
            "=1+1 Corridor",
            "2",
            "FD60S",
            "FAIL",
            "Fire door keep shut sign missing",
            "1x fire door keep shut sign",
        ],
        [
            "FD-03",
            "First Floor Office",
            "1",
            "FD30S",
            "PASS",
            "Door closes and latches cleanly; gaps within tolerance",
            "No remedial action recorded",
        ],
        [
            "FD-04",
            "Second Floor Riser",
            "1",
            "FD90S",
            "PASS",
            "8mm top gap - non-compliant",
            "No remedial action recorded",
        ],
        [
            "FD-05",
            "Third Floor Stairwell",
            "2",
            "FD120",
            "FAIL",
            "Bottom drop seal detached",
            "1x drop seal",
        ],
        [
            "FD-06",
            "Basement Plant Room",
            "1",
            "",
            "FAIL",
            "Loose butt hinge screws",
            "3x grade 13 hinge",
        ],
        [
            "FD-07",
            "Flat 12 Entrance",
            "1",
            "FD30S",
            "NO ACCESS",
            "Occupant out; key unavailable during visit",
            "No remedial action recorded",
        ],
        [
            "FD-08",
            "Roof Access Hatch Lobby",
            "1",
            "FD60S",
            "NOT INSPECTED",
            "Scaffolding blocking safe access to door",
            "No remedial action recorded",
        ],
        [
            "FD-09",
            "Old Boiler Room",
            "1",
            "FD60S",
            "EXCLUDED",
            "Suspect AIB / asbestos boarding adjacent to frame; do not disturb",
            "Excluded pending specialist R&D asbestos survey",
        ],
        [
            "FD-10",
            "Ground Floor Store",
            "2",
            "FD30S",
            "PASS",
            "Satisfactory condition on visual check",
            "No remedial action recorded",
        ],
    ],
    "pdf_col_widths": [54, 118, 52, 60, 82, 214, 214],
}

CONFLICT_DATASET: dict[str, Any] = {
    "name": "CONFLICT_DATASET",
    "metadata": {
        "end_client_name": "Northern Estate Group",
        "contractor_company": "Sentinel Door Surveys Ltd",
        "site_name": "Conflict Parity Wing",
        "site_address": "Conflict Parity Wing, 99 Mill Lane, Leeds, LS1 4AA",
        "survey_date": "16 December 2026",
        "survey_standard": "BS 8214:2026",
        "jurisdiction": "England & Wales",
        "total_doors_declared": 6,
    },
    "preamble_lines": [
        "Client / End-User: Northern Estate Group",
        "Inspecting Contractor: Sentinel Door Surveys Ltd",
        "Project: Conflict Parity Wing",
        "Site Address: Conflict Parity Wing, 99 Mill Lane, Leeds, LS1 4AA",
        "Inspection Date: 16 December 2026",
        "Reference Standard: BS 8214:2026",
        "Jurisdiction: England & Wales",
        "Total door records: 6",
        "Addendum B2: Conflicting revision notes received; superseded door FD-01 schedule pending confirmation.",
    ],
    "headers": [
        "Door ID",
        "Location",
        "Fire Rating",
        "Status",
        "Status Notes",
        "Findings",
        "Proposed Action",
    ],
    "rows": [
        [
            "FD-01 (Block A)",
            "Ground Floor West",
            "FD30S",
            "FAIL",
            "Defective closer noted",
            "Closer leaking oil",
            "1x overhead closer",
        ],
        [
            "FD-01 (Block B)",
            "Ground Floor West",
            "FD60S",
            "PASS",
            "Satisfactory check",
            "All clear",
            "No remedial action recorded",
        ],
        [
            "FD-02",
            "First Floor Core",
            "FD30S",
            "NON-COMPLIANT",
            "Follow up required",
            "Damaged perimeter seal",
            "2x intumescent strip",
        ],
        [
            "FD-03",
            "Second Floor Stair",
            "FD60S",
            "NOT PASSED",
            "Urgent remedial",
            "Door fails to latch",
            "1x drop seal",
        ],
        [
            "FD-04\nFD-05",
            "Third Floor Lobby",
            "FD30S",
            "FAIL\nPASS",
            "Stacked pair",
            "Missing sign\nNone",
            "1x fire door keep shut sign\nNo remedial action recorded",
        ],
    ],
    "pdf_col_widths": [82, 106, 56, 84, 96, 174, 196],
}

_STATUS_TO_NORM: dict[str, str] = {
    "pass": "PASS",
    "fail": "FAIL",
    "no_access": "NO ACCESS",
    "not_inspected": "NOT INSPECTED",
    "excluded": "EXCLUDED",
    "unknown": "UNKNOWN",
}


# ---------------------------------------------------------------------------
# Format Renderers (identical content rendered into CSV, XLSX, PDF, and DOCX)
# ---------------------------------------------------------------------------


def render_csv(dataset: dict[str, Any]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=",", lineterminator="\n")
    for line in dataset["preamble_lines"]:
        writer.writerow([line])
    writer.writerow([])
    writer.writerow(dataset["headers"])
    for row in dataset["rows"]:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def render_xlsx(dataset: dict[str, Any]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Door_Schedule"
    ws.sheet_state = "visible"

    r_idx = 1
    for line in dataset["preamble_lines"]:
        cell = ws.cell(row=r_idx, column=1, value=line)
        cell.data_type = "s"
        cell.number_format = "@"
        r_idx += 1

    r_idx += 1  # blank separator row matching CSV
    for c_idx, header in enumerate(dataset["headers"], start=1):
        cell = ws.cell(row=r_idx, column=c_idx, value=header)
        cell.data_type = "s"
        cell.number_format = "@"
    r_idx += 1

    for row in dataset["rows"]:
        for c_idx, val in enumerate(row, start=1):
            cell = ws.cell(row=r_idx, column=c_idx, value=val)
            # Store literal text strings (e.g. "=1+1 Corridor") as string cells
            # with quotePrefix=True so openpyxl never converts them into uncached formulas.
            cell.data_type = "s"
            cell.number_format = "@"
            if isinstance(val, str) and val.startswith(("=", "+", "-", "@")):
                cell.quotePrefix = True
        r_idx += 1

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def render_pdf(dataset: dict[str, Any]) -> bytes:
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
    meta_style = ParagraphStyle(
        "DiffMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        spaceAfter=2,
    )
    heading_style = ParagraphStyle(
        "DiffHeading",
        parent=styles["Heading3"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=12,
        spaceBefore=6,
        spaceAfter=4,
    )
    cell_style = ParagraphStyle(
        "DiffCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.2,
    )
    hdr_style = ParagraphStyle(
        "DiffHdr",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )

    def _pdf_para(text: str, style: ParagraphStyle) -> Paragraph:
        safe = xml_escape(str(text)).replace("\n", "<br/>")
        return Paragraph(safe, style)

    story: list[Any] = [Paragraph(xml_escape(dataset["name"]), heading_style)]
    for line in dataset["preamble_lines"]:
        story.append(_pdf_para(line, meta_style))
    story.append(Spacer(1, 6))
    story.append(Paragraph("Door Schedule", heading_style))

    table_data = [[_pdf_para(h, hdr_style) for h in dataset["headers"]]]
    for row in dataset["rows"]:
        table_data.append([_pdf_para(cell, cell_style) for cell in row])

    table = Table(table_data, colWidths=dataset["pdf_col_widths"], repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E2E8F0")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(table)
    doc.build(story)
    return buf.getvalue()


def render_docx(dataset: dict[str, Any]) -> bytes:
    def _w_p(text: str) -> str:
        return (
            "<w:p><w:r>"
            f'<w:t xml:space="preserve">{xml_escape(str(text))}</w:t>'
            "</w:r></w:p>"
        )

    def _w_tc(text: str) -> str:
        # Represent multi-line cell values as separate <w:p> elements (standard OOXML).
        lines = str(text).split("\n")
        return f"<w:tc>{''.join(_w_p(ln) for ln in lines)}</w:tc>"

    paragraphs_xml = "".join(_w_p(line) for line in dataset["preamble_lines"])
    rows_xml = []
    for row in [dataset["headers"], *dataset["rows"]]:
        rows_xml.append(f"<w:tr>{''.join(_w_tc(cell) for cell in row)}</w:tr>")
    table_xml = f"<w:tbl>{''.join(rows_xml)}</w:tbl>"

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paragraphs_xml}{_w_p('Door Schedule')}{table_xml}</w:body>"
        "</w:document>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


RENDERERS = {
    "csv": render_csv,
    "xlsx": render_xlsx,
    "pdf": render_pdf,
    "docx": render_docx,
}


# ---------------------------------------------------------------------------
# Canonical Snapshot Builder & Pairwise Unified Diff Reporter
# ---------------------------------------------------------------------------


def _canonicalize_hold_code(reason: str) -> str:
    """Map exact known pipeline hold reasons to stable codes; preserve unknown reasons verbatim."""
    text = str(reason or "").strip()
    low = text.lower()
    if "pass_status_defect_contradiction" in low or "contradicts substantive defect" in low:
        return "PASS_STATUS_DEFECT_CONTRADICTION"
    if "hold_extraction_incomplete" in low:
        return "HOLD_EXTRACTION_INCOMPLETE"
    if "stacked_row_alignment_unsafe" in low:
        return "STACKED_ROW_ALIGNMENT_UNSAFE"
    if "duplicate_header" in low or "duplicate header" in low:
        return "DUPLICATE_HEADER_CONFLICT"
    if "addendum" in low:
        return "ADDENDUM_DETECTED"
    if "conflicting survey notes" in low or "conflicting revision" in low or "supersedes" in low or "superseded" in low:
        return "CONFLICTING_SURVEY_NOTES"
    if "missing fire ratings" in low or "fire rating missing" in low:
        return "UNKNOWN_FIRE_RATING"
    if "unmapped material" in low:
        return "UNMAPPED_MATERIAL"
    if "lack confirmed customer rate-card labour minutes" in low:
        return "MISSING_LABOUR_TIME"
    if "safety/scope hold" in low:
        return "HAZARD_SCOPE_HOLD"
    if "declared door count" in low or "declared row count" in low:
        return "DECLARED_COUNT_MISMATCH"
    if "upstream review hint" in low:
        return "UPSTREAM_REVIEW_HINT"
    if "duplicate/overlapping entry" in low or "duplicate row removed" in low:
        return "DUPLICATE_DOOR"
    if "unrecognised survey status" in low:
        return "UNKNOWN_STATUS"
    return f"RAW:{text}"


def _norm_status_label(val: Any) -> str:
    raw = str(val or "").strip().lower()
    if not raw:
        return "UNKNOWN"
    return _STATUS_TO_NORM.get(raw, raw.upper())


def build_canonical_snapshot(
    parsed: dict[str, Any],
    failed_doors: list[dict[str, Any]],
    passed_doors: list[dict[str, Any]],
    no_access_doors: list[dict[str, Any]],
    not_inspected_doors: list[dict[str, Any]],
    excluded_doors: list[dict[str, Any]],
    proc_warnings: list[str],
    customer_pricing: dict[str, Any],
) -> dict[str, Any]:
    """Build a normalized canonical.json-equivalent snapshot for strict cross-format diffing."""
    all_doors = failed_doors + passed_doors + no_access_doors + not_inspected_doors + excluded_doors
    total_surveyed = len(all_doors)

    census_raw = parsed.get("census") if isinstance(parsed.get("census"), dict) else {}
    census_total = census_raw.get("independent_total")
    declared_doors = parsed.get("total_doors_declared")

    raw_reasons = list(proc_warnings or []) + list(parsed.get("_review_reasons") or [])
    if census_total is not None and census_total != total_surveyed:
        raw_reasons.append(
            f"HOLD_EXTRACTION_INCOMPLETE: Independent Door-ID census found {census_total} "
            f"unique door(s) vs {total_surveyed} extracted — manual reconciliation required."
        )

    needs_review, final_reasons = main.shared_review_decision(
        raw_reasons,
        failed_doors,
        excluded_doors,
        declared_doors,
        total_surveyed,
        is_trial=False,
        rates_source="profile_confirmed",
        needs_review_hint=bool(parsed.get("needs_review")),
        email_rate_mismatch=False,
    )

    unmapped_door_ids = [d.get("door_id") for d in failed_doors if d.get("is_unmapped")]
    quote_blocked = bool(failed_doors and (not customer_pricing.get("ready") or unmapped_door_ids))
    no_remedials_required = (
        total_surveyed > 0
        and not failed_doors
        and not excluded_doors
        and not no_access_doors
        and not not_inspected_doors
        and not any("HOLD_EXTRACTION_INCOMPLETE" in r or "CONTRADICTION" in r for r in final_reasons)
    )
    if no_remedials_required and not quote_blocked and not needs_review:
        release_state = "NO_REMEDIALS_REQUIRED"
    elif quote_blocked:
        release_state = "QUOTE_BLOCKED"
    elif needs_review:
        release_state = "HOLD"
    else:
        release_state = "READY"

    doors_out: list[dict[str, Any]] = []
    for d in all_doors:
        mats_out = [
            {
                "part_code": m.get("part_code"),
                "qty": m.get("qty"),
                "is_unmapped": bool(m.get("is_unmapped")),
                "mat_billing_qty": m.get("mat_billing_qty"),
                "lab_install_qty": m.get("lab_install_qty"),
                "unit_cost_gbp": m.get("unit_cost_gbp"),
                "line_total_gbp": m.get("line_total_gbp"),
            }
            for m in (d.get("materials") or [])
        ]
        doors_out.append(
            {
                "door_uid": d.get("door_uid") or d.get("door_id"),
                "door_id": d.get("door_id"),
                "floor": d.get("floor"),
                "status_norm": _norm_status_label(d.get("status")),
                "original_status": _norm_status_label(d.get("original_status")),
                "rating": d.get("rating"),
                "leaf_count": d.get("leaf_count"),
                "pass_defect_contradiction": bool(d.get("pass_defect_contradiction")),
                "finding_verbatim": d.get("finding_verbatim"),
                "actions_verbatim": d.get("actions_verbatim"),
                "materials": mats_out,
            }
        )

    doors_out.sort(
        key=lambda item: (
            str(item.get("door_uid") or ""),
            str(item.get("door_id") or ""),
            str(item.get("floor") or ""),
            str(item.get("status_norm") or ""),
            str(item.get("rating") or ""),
        )
    )

    hold_codes = sorted({_canonicalize_hold_code(r) for r in final_reasons})

    return {
        "door_count": total_surveyed,
        "census_total": census_total,
        "release_state": release_state,
        "parser_release_state": parsed.get("release_state"),
        "needs_review": bool(needs_review),
        "parser_needs_review": parsed.get("needs_review"),
        "hold_codes": hold_codes,
        "metadata": {
            "end_client_name": parsed.get("end_client_name"),
            "contractor_company": parsed.get("contractor_company"),
            "site_name": parsed.get("site_name"),
            "site_address": parsed.get("site_address"),
            "survey_date": parsed.get("survey_date"),
            "survey_standard": parsed.get("survey_standard"),
            "jurisdiction": parsed.get("jurisdiction"),
            "total_doors_declared": parsed.get("total_doors_declared"),
        },
        "doors": doors_out,
    }


def run_format_pipeline(dataset: dict[str, Any], fmt: str) -> dict[str, Any]:
    """Render one format and execute parse -> process -> rate card -> canonical snapshot."""
    data = RENDERERS[fmt](dataset)
    try:
        parsed = parse_source_bytes(data, fmt)
        failed, passed, no_access, not_inspected, excluded, proc_warnings = (
            main.process_extracted_doors(parsed["doors"])
        )
        customer_pricing = main.apply_customer_rate_cards(
            failed,
            copy.deepcopy(SYNTHETIC_RATE_CARD),
            SYNTHETIC_CUSTOMER_ID,
        )
        snapshot = build_canonical_snapshot(
            parsed,
            failed,
            passed,
            no_access,
            not_inspected,
            excluded,
            proc_warnings,
            customer_pricing,
        )
        return {"ok": True, "format": fmt, "snapshot": snapshot}
    except Exception as exc:  # noqa: BLE001 — capture per-format failure for full 4-way matrix
        return {
            "ok": False,
            "format": fmt,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def run_all_formats(dataset: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {fmt: run_format_pipeline(dataset, fmt) for fmt in FORMATS}


def _unified_diff(left_name: str, left_obj: Any, right_name: str, right_obj: Any) -> str:
    left_lines = json.dumps(left_obj, indent=2, sort_keys=True, ensure_ascii=False).splitlines(keepends=True)
    right_lines = json.dumps(right_obj, indent=2, sort_keys=True, ensure_ascii=False).splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            left_lines,
            right_lines,
            fromfile=left_name,
            tofile=right_name,
            n=2,
        )
    )


def assert_four_way_parity(
    results: dict[str, dict[str, Any]],
    dataset_name: str,
    projector,
    label: str,
) -> None:
    """Assert all 4 formats succeeded and projected canonical views match across all 6 pairs."""
    failures: list[str] = []
    errors = {
        fmt: f"{res['error_type']}: {res['error']}"
        for fmt, res in results.items()
        if not res["ok"]
    }
    if errors:
        failures.append(f"[{dataset_name} :: {label}] Format pipeline error(s):")
        for fmt, err in errors.items():
            failures.append(f"  - {fmt.upper()}: {err}")

    views = {
        fmt: projector(res["snapshot"])
        for fmt, res in results.items()
        if res["ok"]
    }
    for left, right in FORMAT_PAIRS:
        if left not in views or right not in views:
            failures.append(
                f"[{dataset_name} :: {label}] Skipped {left.upper()} vs {right.upper()} "
                "because at least one format failed before snapshot."
            )
            continue
        if views[left] != views[right]:
            diff_text = _unified_diff(
                f"{left.upper()}:{label}",
                views[left],
                f"{right.upper()}:{label}",
                views[right],
            )
            failures.append(
                f"[{dataset_name} :: {label}] Mismatch {left.upper()} vs {right.upper()}:\n{diff_text}"
            )

    if failures:
        pytest.fail("\n".join(failures), pytrace=False)


def _door_field_view(snapshot: dict[str, Any], *fields: str) -> list[dict[str, Any]]:
    return [
        {
            "door_uid": d["door_uid"],
            "door_id": d["door_id"],
            **{f: d[f] for f in fields},
        }
        for d in snapshot["doors"]
    ]


# ---------------------------------------------------------------------------
# Fixtures (cached per module so each dataset runs identically once per test)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def synthetic_results() -> dict[str, dict[str, Any]]:
    return run_all_formats(SYNTHETIC_DATASET)


@pytest.fixture(scope="module")
def conflict_results() -> dict[str, dict[str, Any]]:
    return run_all_formats(CONFLICT_DATASET)


# ---------------------------------------------------------------------------
# SYNTHETIC_DATASET — 4-Format Differential Parity Suite
# ---------------------------------------------------------------------------


def test_synthetic_dataset_all_four_formats_parse_without_error(synthetic_results):
    errors = {
        fmt: f"{res['error_type']}: {res['error']}"
        for fmt, res in synthetic_results.items()
        if not res["ok"]
    }
    assert not errors, f"SYNTHETIC_DATASET failed to run on format(s): {json.dumps(errors, indent=2)}"


def test_synthetic_dataset_four_way_door_count_and_census_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: {"door_count": s["door_count"], "census_total": s["census_total"]},
        "door_count_and_census",
    )


def test_synthetic_dataset_four_way_status_and_contradiction_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: _door_field_view(s, "status_norm", "original_status", "pass_defect_contradiction"),
        "status_norm_and_original_status",
    )


def test_synthetic_dataset_four_way_rating_and_leaf_count_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: _door_field_view(s, "rating", "leaf_count"),
        "rating_and_leaf_count",
    )


def test_synthetic_dataset_four_way_sku_and_material_qty_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: _door_field_view(s, "finding_verbatim", "actions_verbatim", "materials"),
        "sku_mapping_and_material_qtys",
    )


def test_synthetic_dataset_four_way_hold_codes_and_release_state_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: {
            "hold_codes": s["hold_codes"],
            "needs_review": s["needs_review"],
            "release_state": s["release_state"],
            "parser_needs_review": s["parser_needs_review"],
            "parser_release_state": s["parser_release_state"],
        },
        "hold_codes_and_release_state",
    )


def test_synthetic_dataset_four_way_metadata_parity(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: s["metadata"],
        "metadata",
    )


def test_synthetic_dataset_full_canonical_snapshot_exact_4way_equality(synthetic_results):
    assert_four_way_parity(
        synthetic_results,
        "SYNTHETIC_DATASET",
        lambda s: s,
        "full_canonical_snapshot",
    )


def test_synthetic_dataset_ground_truth_semantic_invariants(synthetic_results):
    """Guard against all 4 formats being identically wrong on known specification invariants."""
    violations: list[str] = []
    expected_meta = SYNTHETIC_DATASET["metadata"]
    for fmt, res in synthetic_results.items():
        if not res["ok"]:
            violations.append(f"{fmt.upper()}: pipeline error {res['error_type']}: {res['error']}")
            continue
        snap = res["snapshot"]
        if snap["door_count"] != 10:
            violations.append(f"{fmt.upper()}: expected door_count=10, got {snap['door_count']}")
        if snap["census_total"] != 10:
            violations.append(f"{fmt.upper()}: expected census_total=10, got {snap['census_total']}")
        for key, exp_val in expected_meta.items():
            got_val = snap["metadata"].get(key)
            if got_val != exp_val:
                violations.append(f"{fmt.upper()}: metadata.{key} expected {exp_val!r}, got {got_val!r}")

        by_id = {d["door_id"]: d for d in snap["doors"]}
        fd01 = by_id.get("FD-01")
        if fd01:
            mat_summary = [(m["part_code"], m["qty"], m["is_unmapped"]) for m in fd01["materials"]]
            if mat_summary != [("INTUM_15X4", 2, False), ("CLOSER_OH_EN3", 1, False)]:
                violations.append(f"{fmt.upper()}: FD-01 materials mismatch: {mat_summary!r}")
        fd02 = by_id.get("FD-02")
        if fd02 and fd02.get("floor") != "=1+1 Corridor":
            violations.append(f"{fmt.upper()}: FD-02 floor expected '=1+1 Corridor', got {fd02.get('floor')!r}")
        fd04 = by_id.get("FD-04")
        if fd04:
            if fd04["status_norm"] != "FAIL" or fd04["original_status"] != "PASS" or not fd04["pass_defect_contradiction"]:
                violations.append(
                    f"{fmt.upper()}: FD-04 PASS_STATUS_DEFECT_CONTRADICTION missed — "
                    f"status_norm={fd04['status_norm']!r}, original_status={fd04['original_status']!r}, "
                    f"pass_defect_contradiction={fd04['pass_defect_contradiction']!r}"
                )
        fd06 = by_id.get("FD-06")
        if fd06 and str(fd06.get("rating") or "").lower() not in {"", "unknown"}:
            violations.append(f"{fmt.upper()}: FD-06 blank rating became {fd06.get('rating')!r}")
        fd09 = by_id.get("FD-09")
        if fd09 and fd09["status_norm"] != "EXCLUDED":
            violations.append(f"{fmt.upper()}: FD-09 asbestos scope door expected EXCLUDED, got {fd09['status_norm']!r}")

    if violations:
        pytest.fail("SYNTHETIC_DATASET semantic violations:\n  - " + "\n  - ".join(violations), pytrace=False)


# ---------------------------------------------------------------------------
# CONFLICT_DATASET — Edge-Case 4-Format Differential Parity Suite
# ---------------------------------------------------------------------------


def test_conflict_dataset_full_canonical_snapshot_exact_4way_equality(conflict_results):
    assert_four_way_parity(
        conflict_results,
        "CONFLICT_DATASET",
        lambda s: s,
        "full_canonical_snapshot",
    )


def test_conflict_dataset_safety_and_conflict_invariants(conflict_results):
    """Verify edge-case statuses, Block A/B IDs, addendum/conflict notes, and duplicate headers."""
    violations: list[str] = []
    for fmt, res in conflict_results.items():
        if not res["ok"]:
            violations.append(f"{fmt.upper()}: pipeline error {res['error_type']}: {res['error']}")
            continue
        snap = res["snapshot"]
        doors = snap["doors"]
        door_ids = [d["door_id"] for d in doors]
        if len([d for d in doors if "FD-01" in str(d["door_id"])]) != 2:
            violations.append(
                f"{fmt.upper()}: FD-01 (Block A) and FD-01 (Block B) collapsed/dropped — got IDs {door_ids!r}"
            )
        by_id = {d["door_id"]: d for d in doors}
        for bad_id, label in (("FD-02", "NON-COMPLIANT"), ("FD-03", "NOT PASSED")):
            door = by_id.get(bad_id)
            if not door:
                violations.append(f"{fmt.upper()}: {bad_id} ({label}) missing from output")
            elif door["status_norm"] == "PASS":
                violations.append(f"{fmt.upper()}: {bad_id} ({label}) MISCLASSIFIED AS PASS!")
        if not any(c in snap["hold_codes"] for c in ("ADDENDUM_DETECTED",)):
            violations.append(f"{fmt.upper()}: missing ADDENDUM_DETECTED hold code (got {snap['hold_codes']!r})")
        if not any(c in snap["hold_codes"] for c in ("CONFLICTING_SURVEY_NOTES",)):
            violations.append(f"{fmt.upper()}: missing CONFLICTING_SURVEY_NOTES hold code (got {snap['hold_codes']!r})")
        if "DUPLICATE_HEADER_CONFLICT" not in snap["hold_codes"]:
            violations.append(
                f"{fmt.upper()}: missing DUPLICATE_HEADER_CONFLICT for 'Status' + 'Status Notes' "
                f"(got {snap['hold_codes']!r})"
            )
        if not snap["needs_review"] or snap["release_state"] == "READY":
            violations.append(
                f"{fmt.upper()}: conflict dataset failed to hold — "
                f"needs_review={snap['needs_review']}, release_state={snap['release_state']!r}"
            )

    if violations:
        pytest.fail("CONFLICT_DATASET safety/conflict violations:\n  - " + "\n  - ".join(violations), pytrace=False)


# ---------------------------------------------------------------------------
# Isolated CONFLICT_DATASET Edge Cases (prevent one crash from masking others)
# ---------------------------------------------------------------------------


def _make_edge_dataset(
    name: str,
    headers: list[str],
    rows: list[list[str]],
    *,
    extra_preamble: list[str] | None = None,
    total_declared: int | None = None,
    col_widths: list[int] | None = None,
) -> dict[str, Any]:
    declared = len(rows) if total_declared is None else total_declared
    preamble = [
        "Client / End-User: Northern Estate Group",
        "Inspecting Contractor: Sentinel Door Surveys Ltd",
        "Project: Conflict Parity Wing",
        "Site Address: Conflict Parity Wing, 99 Mill Lane, Leeds, LS1 4AA",
        "Inspection Date: 16 December 2026",
        "Reference Standard: BS 8214:2026",
        "Jurisdiction: England & Wales",
        f"Total door records: {declared}",
        *(extra_preamble or []),
    ]
    return {
        "name": name,
        "metadata": {
            "end_client_name": "Northern Estate Group",
            "contractor_company": "Sentinel Door Surveys Ltd",
            "site_name": "Conflict Parity Wing",
            "site_address": "Conflict Parity Wing, 99 Mill Lane, Leeds, LS1 4AA",
            "survey_date": "16 December 2026",
            "survey_standard": "BS 8214:2026",
            "jurisdiction": "England & Wales",
            "total_doors_declared": declared,
        },
        "preamble_lines": preamble,
        "headers": headers,
        "rows": rows,
        "pdf_col_widths": col_widths or [82, 118, 60, 96, 219, 219],
    }


def test_edge_non_compliant_and_not_passed_parity_and_never_pass():
    ds = _make_edge_dataset(
        "EDGE_NEGATED_STATUS",
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        [
            ["FD-02", "First Floor Core", "FD30S", "NON-COMPLIANT", "See inspection notes", "No remedial action recorded"],
            ["FD-03", "Second Floor Stair", "FD60S", "NOT PASSED", "See inspection notes", "No remedial action recorded"],
        ],
    )
    results = run_all_formats(ds)
    misclassified: list[str] = []
    for fmt, res in results.items():
        if not res["ok"]:
            continue
        for d in res["snapshot"]["doors"]:
            if d["status_norm"] == "PASS" or d["original_status"] == "PASS":
                misclassified.append(
                    f"{fmt.upper()} {d['door_id']}: status_norm={d['status_norm']!r}, original_status={d['original_status']!r}"
                )
    assert not misclassified, "Negated fail statuses misclassified as PASS:\n  - " + "\n  - ".join(misclassified)
    assert_four_way_parity(
        results,
        "EDGE_NEGATED_STATUS",
        lambda s: {
            "doors": _door_field_view(s, "status_norm", "original_status"),
            "release_state": s["release_state"],
            "hold_codes": s["hold_codes"],
        },
        "negated_statuses",
    )


def test_edge_addendum_and_conflicting_note_parity():
    ds = _make_edge_dataset(
        "EDGE_ADDENDUM_CONFLICT",
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        [
            ["FD-01", "Ground Floor West", "FD30S", "PASS", "Satisfactory check", "No remedial action recorded"],
        ],
        extra_preamble=[
            "Addendum B2: Conflicting revision notes received; superseded door FD-01 schedule pending confirmation."
        ],
    )
    results = run_all_formats(ds)
    assert_four_way_parity(
        results,
        "EDGE_ADDENDUM_CONFLICT",
        lambda s: {
            "hold_codes": s["hold_codes"],
            "needs_review": s["needs_review"],
            "release_state": s["release_state"],
            "parser_needs_review": s["parser_needs_review"],
            "parser_release_state": s["parser_release_state"],
        },
        "addendum_and_conflict_holds",
    )
    for fmt, res in results.items():
        if res["ok"]:
            assert "ADDENDUM_DETECTED" in res["snapshot"]["hold_codes"], f"{fmt}: missing ADDENDUM_DETECTED"
            assert "CONFLICTING_SURVEY_NOTES" in res["snapshot"]["hold_codes"], f"{fmt}: missing CONFLICTING_SURVEY_NOTES"


def test_edge_block_a_vs_block_b_door_ids_parity():
    ds = _make_edge_dataset(
        "EDGE_BLOCK_A_B",
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        [
            ["FD-01 (Block A)", "Ground Floor West", "FD30S", "FAIL", "Closer leaking oil", "1x overhead closer"],
            ["FD-01 (Block B)", "Ground Floor West", "FD60S", "PASS", "All clear", "No remedial action recorded"],
        ],
    )
    results = run_all_formats(ds)
    assert_four_way_parity(
        results,
        "EDGE_BLOCK_A_B",
        lambda s: {
            "door_count": s["door_count"],
            "census_total": s["census_total"],
            "doors": _door_field_view(s, "status_norm", "rating"),
            "hold_codes": s["hold_codes"],
        },
        "block_a_vs_block_b",
    )
    for fmt, res in results.items():
        if res["ok"]:
            assert res["snapshot"]["door_count"] == 2, f"{fmt}: expected 2 distinct doors for Block A and Block B"


def test_edge_duplicate_mapped_headers_parity():
    ds = _make_edge_dataset(
        "EDGE_DUP_HEADERS",
        ["Door ID", "Location", "Fire Rating", "Status", "Status Notes", "Findings", "Proposed Action"],
        [
            ["FD-01", "Ground Floor West", "FD30S", "FAIL", "Defective closer noted", "Closer leaking oil", "1x overhead closer"],
        ],
        col_widths=[58, 108, 56, 62, 102, 204, 204],
    )
    results = run_all_formats(ds)
    assert_four_way_parity(
        results,
        "EDGE_DUP_HEADERS",
        lambda s: {
            "door_count": s["door_count"],
            "doors": _door_field_view(s, "status_norm", "original_status"),
            "hold_codes": s["hold_codes"],
        },
        "duplicate_mapped_headers",
    )
    for fmt, res in results.items():
        if res["ok"]:
            assert "DUPLICATE_HEADER_CONFLICT" in res["snapshot"]["hold_codes"], (
                f"{fmt}: missing DUPLICATE_HEADER_CONFLICT"
            )


def test_edge_stacked_multiline_cell_parity():
    ds = _make_edge_dataset(
        "EDGE_STACKED_CELL",
        ["Door ID", "Location", "Fire Rating", "Status", "Findings", "Proposed Action"],
        [
            [
                "FD-04\nFD-05",
                "Third Floor Lobby",
                "FD30S",
                "FAIL\nPASS",
                "Missing sign\nNone",
                "1x fire door keep shut sign\nNo remedial action recorded",
            ],
        ],
        total_declared=2,
    )
    results = run_all_formats(ds)
    assert_four_way_parity(
        results,
        "EDGE_STACKED_CELL",
        lambda s: {
            "door_count": s["door_count"],
            "census_total": s["census_total"],
            "doors": _door_field_view(s, "status_norm", "original_status"),
            "hold_codes": s["hold_codes"],
        },
        "stacked_multiline_cell",
    )
    for fmt, res in results.items():
        if res["ok"]:
            assert res["snapshot"]["door_count"] == 2, f"{fmt}: expected 2 doors from stacked FD-04/FD-05 cell"

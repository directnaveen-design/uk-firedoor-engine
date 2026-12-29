
import json
import math
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from xml.sax.saxutils import escape
import openpyxl
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.worksheet.datavalidation import DataValidation
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib import colors
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import Flowable
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.lib.utils import simpleSplit
from catalog import CATALOG_VERSION, LAST_VERIFIED_DATE

# External photo portals are intentionally disabled. Photo evidence must remain source-supplied.
TALLY_BASE_URL = ""

STAGE1_BOUNDARY_TEXT = (
    "Stage 1 Desktop Estimating Aid only. Not a physical fire-door inspection, Fire Risk Assessment (FRA), "
    "BM TRADA/FIRAS certification, or Building Safety Act 2022 compliance sign-off. All schedules, quantities, "
    "and rates require review and written sign-off by the contractor's qualified QS before tender submission."
)

def stage1_boundary_text(jurisdiction: str | None = None) -> str:
    """Return a jurisdiction-aware Stage 1 limitation without misapplying England-only legislation."""
    value = re.sub(r"[^a-z]+", " ", str(jurisdiction or "England & Wales").casefold()).strip()
    if value in {"scotland", "northern ireland", "ni", "wales"}:
        return (
            "Stage 1 Desktop Estimating Aid only. Not a physical fire-door inspection, Fire Risk Assessment (FRA), "
            "BM TRADA/FIRAS certification, or statutory building/fire-safety compliance sign-off under the "
            "applicable national framework. All schedules, quantities, and rates require review and written "
            "sign-off by the contractor's qualified QS before tender submission."
        )
    return STAGE1_BOUNDARY_TEXT


def _brand_operator_name() -> str:
    raw = safe_plain_text(os.getenv("BRAND_OPERATOR_NAME"), "")
    # Never use Gmail profile/display handles as white-label branding.
    return raw or "UK Fire Door Estimating Desk"
GBP_FMT = "\u00a3#,##0.00"
UNMAPPED_LABEL = "Bespoke / Specialist Item — Manual Trade Quote Required"
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def truncate_word_boundary(text: str, max_len: int) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= max_len:
        return s
    cut = s[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut if cut else s[:max_len]


def build_tally_link(building: str, door_id: str, defect: str) -> str:
    """External photo portal removed; return no hyperlink."""
    return ""


def safe_plain_text(val, default: str = "") -> str:
    """Normalize control chars, stray HTML entity semicolons, and whitespace."""
    if val is None:
        return default
    s = _CTRL_RE.sub(" ", str(val)).strip()
    s = re.sub(r"\b(R&D|M&E);", r"\1", s)
    return s if s else default


def safe_pdf_display_text(val, default: str = "") -> str:
    """Remove only a single Excel escape apostrophe before a formula prefix for PDF display."""
    s = safe_plain_text(val, default)
    if len(s) > 1 and s[0] == "'" and s[1] in _FORMULA_PREFIXES:
        s = s[1:]
    return s


def natural_door_id_sort_key(value) -> tuple:
    """Case-insensitive natural sort key for mixed and unpadded door identifiers."""
    return tuple(
        (1, int(token)) if token.isdigit() else (0, token.casefold())
        for token in re.split(r"(\d+)", safe_plain_text(value, ""))
        if token
    )

def safe_excel_text(val, default: str = "") -> str:
    """Sanitize control chars and neutralize Excel formula / DDE injection."""
    s = safe_plain_text(val, default)
    if not s:
        return default
    if s[0] in _FORMULA_PREFIXES:
        return "'" + s
    return s


def clean_contractor_name(raw_name: str, client_company: str = "") -> str:
    s = safe_plain_text(raw_name, "")
    if not s:
        return "UK Fire Door Remediation Contractor"
    return s


def _safe_float(val, default: float | None = 0.0) -> float | None:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _parse_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", "null", "none", ""):
            return False
    return default


def _safe_int(val, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        if not math.isfinite(f):
            return default
        return int(round(f))
    except (ValueError, TypeError):
        return default


def _parse_strict_qty(val) -> tuple[int | None, bool]:
    if val is None or isinstance(val, bool):
        return None, True
    try:
        f = float(val)
        if not math.isfinite(f) or f <= 0 or not f.is_integer():
            return None, True
        return int(f), False
    except (ValueError, TypeError):
        return None, True


def normalize_material_display(name: str, is_unmapped: bool, door_id: str = "") -> str:
    raw = safe_plain_text(name, "")
    if is_unmapped or "UNMAPPED" in raw.upper() or "MANUAL TRADE QUOTE" in raw.upper():
        cleaned = re.sub(r"^UNMAPPED(?:\s*\[[^\]]*\])?\s*[:\-–—]?\s*", "", raw, flags=re.IGNORECASE)
        cleaned = re.sub(r"Bespoke\s*/\s*Specialist\s*Item", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"Manual\s*Trade\s*Quote\s*Required", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"^[\s:—–-]+|[\s:—–-]+$", "", cleaned).strip()
        spec = cleaned if cleaned else "Bespoke / Specialist Item"
        door_tag = safe_plain_text(door_id, "Unknown")
        return f"UNMAPPED [{door_tag}]: {spec} — Manual Trade Quote Required"
    return raw if raw else UNMAPPED_LABEL


_LABOUR_ONLY_SENTINELS = frozenset({
    "no parts required",
    "no_parts_req",
    "client-supplied (labour only)",
    "labour only — no parts required",
    "labour only",
})


def get_door_materials(d: dict) -> list[dict]:
    door_id = safe_plain_text(d.get("door_id"), "Unknown")
    mats = d.get("materials")
    if isinstance(mats, list) and len(mats) > 0:
        out = []
        for m in mats:
            if not isinstance(m, dict):
                out.append({
                    "part_needed": normalize_material_display("UNMAPPED — spec required", True, door_id),
                    "unit": "Item", "qty": None, "unit_cost_gbp": None, "is_unmapped": True,
                })
                continue
            missing_identity = (
                not safe_plain_text(m.get("part_code"), "")
                and not safe_plain_text(m.get("part_needed"), "")
                and not safe_plain_text(m.get("custom_description"), "")
            )
            raw_name = safe_plain_text(m.get("part_needed") or m.get("custom_description"), UNMAPPED_LABEL)
            code_low = safe_plain_text(m.get("part_code"), "").lower()
            if raw_name.lower() in _LABOUR_ONLY_SENTINELS or code_low == "no_parts_req":
                continue
            is_unm = (
                missing_identity
                or _parse_bool(m.get("is_unmapped", False))
                or "UNMAPPED" in raw_name.upper()
                or "MANUAL TRADE QUOTE" in raw_name.upper()
            )
            qty, bad_qty = _parse_strict_qty(m.get("qty"))
            unit_cost = _safe_float(m.get("unit_cost_gbp", 0.0), 0.0)
            if bad_qty or qty is None:
                is_unm = True
                qty = None
                unit_cost = None
                raw_name = f"UNMAPPED: {raw_name} (Specification / quantity required)"
            if is_unm:
                unit_cost = None
            elif unit_cost <= 0:
                is_unm = True
                unit_cost = None
            out.append({
                "part_needed": normalize_material_display(raw_name, is_unm, door_id),
                "unit": safe_plain_text(m.get("unit"), "Unit"),
                "qty": qty,
                "unit_cost_gbp": unit_cost,
                "is_unmapped": is_unm,
            })
        return out

    has_explicit_part = bool(
        safe_plain_text(d.get("part_needed"), "")
        or safe_plain_text(d.get("part_code"), "")
    )
    if not has_explicit_part:
        return []
    part_name = safe_plain_text(d.get("part_needed"), UNMAPPED_LABEL)
    if part_name.lower() in _LABOUR_ONLY_SENTINELS or safe_plain_text(d.get("part_code"), "").lower() == "no_parts_req":
        return []
    is_unm = (
        _parse_bool(d.get("is_unmapped", False))
        or "UNMAPPED" in part_name.upper()
        or "MANUAL TRADE QUOTE" in part_name.upper()
    )
    qty, bad_qty = _parse_strict_qty(d.get("qty"))
    unit_cost = _safe_float(d.get("unit_cost_gbp", 0.0), 0.0)
    if bad_qty or qty is None:
        is_unm = True
        qty = None
        unit_cost = None
        part_name = f"UNMAPPED: {part_name} (Specification / quantity required)"
    if is_unm or unit_cost <= 0:
        is_unm = True
        unit_cost = None
    return [{
        "part_needed": normalize_material_display(part_name, is_unm, door_id),
        "unit": safe_plain_text(d.get("unit"), "Unit"),
        "qty": qty,
        "unit_cost_gbp": unit_cost,
        "is_unmapped": is_unm,
    }]


def format_surveyed_label(total_leaves: int, declared_doorsets) -> str:
    if declared_doorsets is not None:
        ds = _safe_int(declared_doorsets, 0)
        if ds > 0 and ds != total_leaves:
            return f"{total_leaves} Leaves ({ds} Doorsets)"
    return str(total_leaves)


def generate_excel_pack(building_info: dict, doors: list, output_path: str):
    wb = openpyxl.Workbook()
    wb.calculation.calcMode = "auto"
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.forceFullCalc = True

    navy_fill = PatternFill("solid", fgColor="1B365D")
    blue_fill = PatternFill("solid", fgColor="2C5282")
    light_fill = PatternFill("solid", fgColor="EDF2F7")
    yellow_fill = PatternFill("solid", fgColor="FEF9C3")
    p1_fill = PatternFill("solid", fgColor="FEE2E2")
    p2_fill = PatternFill("solid", fgColor="FEF3C7")
    p3_fill = PatternFill("solid", fgColor="DCFCE7")
    white_fill = PatternFill("solid", fgColor="FFFFFF")

    white_bold = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=15, bold=True, color="1B365D")
    bold_font = Font(name="Calibri", size=11, bold=True)
    warn_font = Font(name="Calibri", size=10, bold=True, color="991B1B")
    ok_font = Font(name="Calibri", size=10, bold=True, color="166534")
    reg_font = Font(name="Calibri", size=10)
    link_font = Font(name="Calibri", size=10, underline="single", color="0563C1")

    thin_side = Side(border_style="thin", color="CBD5E0")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    unlocked = Protection(locked=False)
    locked = Protection(locked=True)

    client_company = safe_excel_text(building_info.get("client_company"), "Commercial Client")
    contractor_company = safe_excel_text(clean_contractor_name(building_info.get("contractor_company"), client_company))
    raw_site = safe_plain_text(building_info.get("building_name"), "Commercial Site").lstrip("–-— ").strip()
    building_name = safe_excel_text(raw_site, "Commercial Site")
    survey_standard = safe_excel_text(building_info.get("survey_standard"), "Not stated in supplied survey — manual confirmation required")
    standard_version = safe_excel_text(
        building_info.get("estimate_reference_standard") or building_info.get("standard_version"),
        "BS 8214:2026",
    )
    survey_date = safe_excel_text(building_info.get("survey_date"), "")

    # Pre-build Material_Breakdown rows with unique Row Ref (R001, R002, ...)
    # linking each Carpenter_Schedule row cleanly to its exact breakdown rows
    breakdown_rows = []
    unique_parts = {}  # key: (part_needed_excel, unit_excel) -> is_unmapped
    has_unmapped_any = False

    for r_offset, d in enumerate(doors):
        row_uid = f"R{r_offset + 1:03d}"
        door_id_excel = safe_excel_text(d.get("door_id"), "Unknown")
        mats = get_door_materials(d)
        for m in mats:
            part_excel = safe_excel_text(m["part_needed"], UNMAPPED_LABEL)
            unit_excel = safe_excel_text(m["unit"], "Unit")
            breakdown_rows.append((
                door_id_excel,
                part_excel,
                unit_excel,
                m["qty"],
                m["unit_cost_gbp"],
                m["is_unmapped"],
                row_uid,
            ))
            if m["is_unmapped"] or m["unit_cost_gbp"] <= 0:
                has_unmapped_any = True
            part_key = (part_excel.casefold(), unit_excel.casefold())
            if part_key not in unique_parts:
                unique_parts[part_key] = [part_excel, unit_excel, m["is_unmapped"]]
            else:
                unique_parts[part_key][2] = unique_parts[part_key][2] or m["is_unmapped"]

    # Dynamic formula ceilings so large 500+ door surveys never drop rows
    carp_max_row = max(500, 5 + len(doors) + 50)
    mb_max_row = max(500, 5 + len(breakdown_rows) + 50)

    # Cross-platform unpriced/invalid price counter (catches 0, negative, blank, or text like "TBD")
    unpriced_expr = (
        f'SUMPRODUCT((Material_Breakdown!$B$5:$B${mb_max_row}<>"")'
        f'*(((NOT(ISNUMBER(Material_Breakdown!$D$5:$D${mb_max_row})))'
        f'+(Material_Breakdown!$D$5:$D${mb_max_row}<=0)'
        f'+NOT(ISNUMBER(Material_Breakdown!$E$5:$E${mb_max_row}))'
        f'+(Material_Breakdown!$E$5:$E${mb_max_row}<=0))>0))'
    )
    needs_review_flag = _parse_bool(building_info.get("needs_review", False))
    rate_bad_expr = (
        "NOT(ISNUMBER('1Click_Quote_Calculator'!$C$5)),'1Click_Quote_Calculator'!$C$5<=0,'1Click_Quote_Calculator'!$C$5>500,"
        "NOT(ISNUMBER('1Click_Quote_Calculator'!$C$6)),'1Click_Quote_Calculator'!$C$6<0,'1Click_Quote_Calculator'!$C$6>1,"
        "NOT(ISNUMBER('1Click_Quote_Calculator'!$C$7)),'1Click_Quote_Calculator'!$C$7<0,'1Click_Quote_Calculator'!$C$7>0.5,"
        "NOT(ISNUMBER('1Click_Quote_Calculator'!$C$13)),'1Click_Quote_Calculator'!$C$13<0,'1Click_Quote_Calculator'!$C$13>50000"
    )
    vat_treatment_bad_expr = "'1Click_Quote_Calculator'!$C$17=\"\""
    qa_block_expr = (
        f'OR({unpriced_expr}>0, UPPER(TRIM(\'1Click_Quote_Calculator\'!$C$18))<>"APPROVED", {rate_bad_expr}, {vat_treatment_bad_expr})'
        if needs_review_flag else
        f"OR({unpriced_expr}>0, {rate_bad_expr}, {vat_treatment_bad_expr})"
    )

    # =========================================================================
    # TAB 1: Executive_Dashboard
    # =========================================================================
    ws_dash = wb.active
    ws_dash.title = "Executive_Dashboard"
    ws_dash["B2"] = "FIRE DOOR REMEDIATION SCHEDULE & STAGE 1 DESKTOP ESTIMATE"
    ws_dash["B2"].font = title_font
    ws_dash["B3"] = f"Prepared by: {contractor_company} | Client: {client_company} | Site: {building_name}"
    ws_dash["B4"] = (
        f"Survey Standard: {survey_standard} | Estimate Reference: {standard_version} | "
        f"Survey / Report Date: {survey_date} | Trade Catalogue v{CATALOG_VERSION} (Verified {LAST_VERIFIED_DATE})"
    )

    ws_dash.merge_cells("B6:C6")
    ws_dash["B6"] = (
        f'=IF({unpriced_expr}>0,'
        f'"QUOTE BLOCKED — ESTIMATOR REVIEW REQUIRED: "&{unpriced_expr}'
        f'&" item(s) unpriced or invalid in Material_Breakdown — enter valid positive trade price (> £0) to unlock.",'
        f'IF({qa_block_expr},'
        f'"QUOTE BLOCKED — QA REVIEW FLAGS ACTIVE: Verify PDF review flags & type APPROVED in 1Click_Quote_Calculator!C18 to unlock.",'
        f'"OK: All active remedial materials priced and QA verified."))'
    )
    ws_dash["B6"].fill = p1_fill if (has_unmapped_any or needs_review_flag) else p3_fill
    ws_dash["B6"].font = warn_font if (has_unmapped_any or needs_review_flag) else ok_font
    ws_dash["B6"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws_dash["B6"].border = border
    ws_dash["C6"].border = border
    ws_dash.row_dimensions[6].height = 38

    ws_dash.conditional_formatting.add(
        "B6:C6",
        FormulaRule(formula=[f"{unpriced_expr}>0"], fill=p1_fill, font=warn_font),
    )
    ws_dash.conditional_formatting.add(
        "B6:C6",
        FormulaRule(formula=[f"NOT({qa_block_expr})"], fill=p3_fill, font=ok_font),
    )

    ws_dash["B8"] = "AUDIT KPI METRIC"
    ws_dash["C8"] = "VALUE"
    for col in ["B8", "C8"]:
        ws_dash[col].fill = navy_fill
        ws_dash[col].font = white_bold
        ws_dash[col].alignment = Alignment(horizontal="center")

    passed_ids = building_info.get("passed_ids") or []
    no_access_ids = building_info.get("no_access_ids") or []
    excluded_doors = building_info.get("excluded_doors") or []
    excluded_summary = "; ".join(
        f"{safe_plain_text(e.get('door_id'), 'Unknown')} ({safe_plain_text(e.get('reason'), 'Excluded')})"
        for e in excluded_doors
    ) or "None"
    total_leaves = _safe_int(building_info.get("total_doors_surveyed", len(doors)), len(doors))
    surveyed_display = format_surveyed_label(total_leaves, building_info.get("total_doorsets_declared"))

    kpis = [
        ("Total Surveyed (Leaves / Doorsets)", surveyed_display),
        ("Survey Marked PASS (No Remedial Scope Listed)", _safe_int(building_info.get("passed_count", 0), 0)),
        ("Failed / Active Carpentry Scope", f"=COUNTA(Carpenter_Schedule!A5:A{carp_max_row})"),
        ("No Access (Re-Book Required)", _safe_int(building_info.get("no_access_count", 0), 0)),
        ("Excluded / On Hold (Asbestos / M&E / IPC)", _safe_int(building_info.get("excluded_count", len(excluded_doors)), len(excluded_doors))),
        ("Critical Priority (P0 / Critical P1)", f'=COUNTIF(Carpenter_Schedule!K5:K{carp_max_row}, "Critical*")'),
        ("High Priority (P1 - Urgent)", f'=COUNTIF(Carpenter_Schedule!K5:K{carp_max_row}, "*High*")'),
        ("Medium Priority (P2 - Standard)", f'=COUNTIF(Carpenter_Schedule!K5:K{carp_max_row}, "Medium (P2)")'),
        ("Low Priority (P3 - Advisory)", f'=COUNTIF(Carpenter_Schedule!K5:K{carp_max_row}, "Low (P3)")'),
        ("Total Estimated Joinery Labour (Hours)", f"=ROUND(SUM(Carpenter_Schedule!J5:J{carp_max_row})/60, 2)"),
    ]

    for idx, (label, val) in enumerate(kpis, start=9):
        ws_dash[f"B{idx}"] = label
        ws_dash[f"B{idx}"].font = bold_font
        ws_dash[f"B{idx}"].border = border
        ws_dash[f"C{idx}"] = val
        ws_dash[f"C{idx}"].font = bold_font
        ws_dash[f"C{idx}"].alignment = Alignment(horizontal="center")
        ws_dash[f"C{idx}"].border = border

    # Numeric source value for the first dashboard KPI; do not store a display string.
    ws_dash["C9"] = int(total_leaves)
    ws_dash["C9"].number_format = "0"
    ws_dash["B20"] = "Survey Marked PASS Door IDs (No Remedial Action Listed)"
    ws_dash["B20"].font = bold_font
    ws_dash["B20"].fill = p3_fill
    ws_dash["B20"].border = border
    ws_dash["C20"] = safe_excel_text(", ".join(str(x) for x in passed_ids), "None")
    ws_dash["C20"].font = reg_font
    ws_dash["C20"].border = border
    ws_dash["C20"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws_dash.row_dimensions[20].height = 28

    ws_dash["B21"] = "No Access Door IDs (Re-Booking List)"
    ws_dash["B21"].font = bold_font
    ws_dash["B21"].fill = light_fill
    ws_dash["B21"].border = border
    ws_dash["C21"] = safe_excel_text(", ".join(str(x) for x in no_access_ids), "None")
    ws_dash["C21"].font = reg_font
    ws_dash["C21"].border = border
    ws_dash["C21"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws_dash.row_dimensions[21].height = 28

    ws_dash["B22"] = "Quarantined / Excluded Doors (Asbestos / M&E)"
    ws_dash["B22"].font = bold_font
    ws_dash["B22"].fill = p1_fill
    ws_dash["B22"].border = border
    ws_dash["C22"] = safe_excel_text(excluded_summary, "None")
    ws_dash["C22"].font = reg_font
    ws_dash["C22"].border = border
    ws_dash["C22"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws_dash.row_dimensions[22].height = 34

    ws_dash.merge_cells("B26:C26")
    ws_dash["B26"] = stage1_boundary_text(building_info.get("jurisdiction"))
    ws_dash["B26"].font = Font(name="Calibri", size=9, italic=True, color="475569")
    ws_dash["B26"].alignment = Alignment(wrap_text=True, vertical="top")
    ws_dash.row_dimensions[26].height = 54
    ws_dash.column_dimensions["B"].width = 48
    ws_dash.column_dimensions["C"].width = 65

    # =========================================================================
    # TAB 2: Carpenter_Schedule
    # =========================================================================
    ws_carp = wb.create_sheet("Carpenter_Schedule")
    ws_carp["A2"] = f"BS 8214 CARPENTER SCHEDULE OF WORKS - {building_name}"
    ws_carp["A2"].font = title_font

    headers = [
        "Door ID", "Floor / Location", "Rating", "Recorded Defect",
        "BS 8214 Remedial Action", "Proposed Materials (See Material_Breakdown)", "Total Qty",
        "Unit Part (\u00a3)", "Total Parts (\u00a3)", "Labour (Mins)",
        "Priority", "Field Sign-Off Portal", "Row Ref"
    ]
    for c_idx, h in enumerate(headers, start=1):
        cell = ws_carp.cell(4, c_idx, h)
        cell.fill = blue_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    for r_offset, d in enumerate(doors):
        r = 5 + r_offset
        row_uid = f"R{r_offset + 1:03d}"
        door_id_plain = safe_plain_text(d.get("door_id"), "Unknown")
        door_id = safe_excel_text(door_id_plain, "Unknown")
        floor = safe_excel_text(d.get("floor"), "Unknown")
        rating = safe_excel_text(d.get("rating"), "Unknown")
        defect_plain = safe_plain_text(d.get("defect"), "Unspecified defect")
        defect = safe_excel_text(defect_plain, "Unspecified defect")
        remedial_action = safe_excel_text(d.get("remedial_action"), "MANUAL REVIEW REQUIRED")
        priority = safe_excel_text(d.get("priority") or d.get("priority_text"), "Not stated")

        mats = get_door_materials(d)
        if len(mats) == 0:
            mat_display = safe_excel_text(d.get("materials_summary") or d.get("part_needed"), "Labour Only / No Additional Parts")
            unit_display = 0.0
        elif len(mats) == 1:
            mat_display = safe_excel_text(mats[0]["part_needed"], UNMAPPED_LABEL)
            # Dynamic formula so manual price edits in Material_Breakdown flow back here automatically
            unit_display = f"=IF(G{r}>0, I{r}/G{r}, 0)"
        else:
            mat_display = safe_excel_text("; ".join(f"{m['qty']}x {m['part_needed']}" for m in mats))
            unit_display = "Multi (see Breakdown)"

        labour_mins = max(0, _safe_int(d.get("labour_mins", 0), 0))
        # Do not add quantities measured in different units. This column is numeric only
        # where every item uses the same unit and every quantity is explicit.
        material_units = {str(m.get("unit") or "").strip().casefold() for m in mats}
        explicit_qty = [m.get("qty") for m in mats]
        if len(material_units) <= 1 and all(isinstance(q, (int, float)) and not isinstance(q, bool) for q in explicit_qty):
            qty_formula = sum(explicit_qty) if explicit_qty else 0
        else:
            qty_formula = ""
        parts_total_formula = (
            f"=SUMPRODUCT((Material_Breakdown!$G$5:$G${mb_max_row}=M{r})*1,"
            f" Material_Breakdown!$F$5:$F${mb_max_row})"
        )

        row_vals = [
            door_id,
            floor,
            rating,
            defect,
            remedial_action,
            mat_display,
            qty_formula,
            unit_display,
            parts_total_formula,
            labour_mins,
            priority,
            "Tap to Upload Photo",
            row_uid,
        ]
        for c_idx, val in enumerate(row_vals, start=1):
            cell = ws_carp.cell(r, c_idx, val)
            if c_idx == 12:
                cell.value = "Photo evidence not supplied"
                cell.font = reg_font
            else:
                cell.font = reg_font
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if c_idx == 8 and (isinstance(val, (int, float)) or str(val).startswith("=")):
                cell.number_format = GBP_FMT
            if c_idx == 9:
                cell.number_format = GBP_FMT
            if c_idx == 6 and "MANUAL TRADE QUOTE" in str(val).upper():
                cell.fill = p1_fill
                cell.font = warn_font
            if c_idx == 11:
                if "Critical" in str(val) or "High" in str(val):
                    cell.fill = p1_fill
                elif "Medium" in str(val):
                    cell.fill = p2_fill
                else:
                    cell.fill = p3_fill

    col_widths = [20, 16, 10, 34, 38, 46, 10, 16, 14, 13, 15, 22, 10]
    for idx, w in enumerate(col_widths, start=1):
        ws_carp.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w
    ws_carp.auto_filter.ref = f"A4:M{4 + len(doors)}"
    ws_carp.protection.autoFilter = False
    ws_carp.protection.sheet = True

    # =========================================================================
    # TAB 3: Material_Order_BoM (100% live-linked to Material_Breakdown!F)
    # =========================================================================
    ws_bom = wb.create_sheet("Material_Order_BoM")
    ws_bom["A2"] = "IRONMONGERY & INTUMESCENT MATERIAL ORDER LIST (BoM)"
    ws_bom["A2"].font = title_font

    bom_headers = [
        "Proposed Material / Ironmongery",
        "Unit",
        "Total Qty Needed",
        "Effective Unit Cost (\u00a3)",
        "Total Material Cost (\u00a3)",
    ]
    for c_idx, h in enumerate(bom_headers, start=1):
        cell = ws_bom.cell(4, c_idx, h)
        cell.fill = navy_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    parts_list = list(unique_parts.values()) or [["No Catalogue Materials Required", "Unit", False]]
    for idx, (p_name, p_unit, is_unm) in enumerate(parts_list):
        r = 5 + idx
        c_name = ws_bom.cell(r, 1, p_name)
        c_name.border = border
        c_name.alignment = Alignment(vertical="center", wrap_text=True)

        c_unit_lbl = ws_bom.cell(r, 2, p_unit)
        c_unit_lbl.border = border
        c_unit_lbl.alignment = Alignment(horizontal="center", vertical="center")

        c_qty = ws_bom.cell(
            r,
            3,
            f"=SUMPRODUCT((Material_Breakdown!$B$5:$B${mb_max_row}=A{r})"
            f"*(Material_Breakdown!$C$5:$C${mb_max_row}=B{r})*1,"
            f" Material_Breakdown!$D$5:$D${mb_max_row})",
        )
        c_qty.border = border
        c_qty.alignment = Alignment(horizontal="center", vertical="center")

        # Live effective unit cost derived from Material_Breakdown totals
        c_unit_cost = ws_bom.cell(r, 4, f"=IF(C{r}>0, E{r}/C{r}, 0)")
        c_unit_cost.number_format = GBP_FMT
        c_unit_cost.border = border

        # Live line total summed directly from Material_Breakdown!F (picks up manual trade prices!)
        c_tot = ws_bom.cell(
            r,
            5,
            f"=SUMPRODUCT((Material_Breakdown!$B$5:$B${mb_max_row}=A{r})"
            f"*(Material_Breakdown!$C$5:$C${mb_max_row}=B{r})*1,"
            f" Material_Breakdown!$F$5:$F${mb_max_row})",
        )
        c_tot.number_format = GBP_FMT
        c_tot.border = border

        for c_cell in (c_name, c_unit_lbl, c_qty, c_unit_cost, c_tot):
            c_cell.font = warn_font if is_unm else reg_font
            if is_unm:
                c_cell.fill = p1_fill

    tot_r = 5 + len(parts_list)
    ws_bom.cell(tot_r, 1, "TOTAL MATERIAL COST").font = bold_font
    ws_bom.cell(tot_r, 1).fill = light_fill
    ws_bom.cell(tot_r, 1).border = border
    for col_i in (2, 3, 4):
        ws_bom.cell(tot_r, col_i, "").fill = light_fill
        ws_bom.cell(tot_r, col_i).border = border
    c_bom_sum = ws_bom.cell(tot_r, 5, f"=SUM(E5:E{tot_r - 1})")
    c_bom_sum.font = bold_font
    c_bom_sum.fill = light_fill
    c_bom_sum.number_format = GBP_FMT
    c_bom_sum.border = border

    # Conditional formatting on BoM rows: highlight red when qty > 0 and effective total <= 0
    if len(parts_list) > 0:
        ws_bom.conditional_formatting.add(
            f"A5:E{tot_r - 1}",
            FormulaRule(formula=["AND($C5>0, $E5<=0)"], fill=p1_fill, font=warn_font),
        )
        ws_bom.conditional_formatting.add(
            f"A5:E{tot_r - 1}",
            FormulaRule(formula=["AND($C5>0, $E5>0)"], fill=white_fill, font=reg_font),
        )

    for idx, w in enumerate([58, 14, 16, 20, 22], start=1):
        ws_bom.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w

    # =========================================================================
    # TAB 4: 1Click_Quote_Calculator
    # =========================================================================
    ws_q = wb.create_sheet("1Click_Quote_Calculator")
    ws_q["B2"] = "1-CLICK CLIENT QUOTATION CALCULATOR (EDIT YELLOW CELLS)"
    ws_q["B2"].font = title_font

    ws_q.merge_cells("B3:C3")
    ws_q["B3"] = (
        f'=IF({unpriced_expr}>0,'
        f'"QUOTE BLOCKED: "&{unpriced_expr}'
        f'&" unpriced or invalid item(s) in Material_Breakdown — enter valid positive trade cost (> £0) to unlock!",'
        f'IF({qa_block_expr},'
        f'"QUOTE BLOCKED — QA FLAGS ACTIVE: Review PDF flags and type APPROVED in cell C18 below to unlock.",'
        f'"OK: All material line items priced and QA verified."))'
    )
    ws_q["B3"].fill = p1_fill if (has_unmapped_any or needs_review_flag) else p3_fill
    ws_q["B3"].font = warn_font if (has_unmapped_any or needs_review_flag) else ok_font
    ws_q["B3"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws_q["B3"].border = border
    ws_q["C3"].border = border
    ws_q.row_dimensions[3].height = 38

    ws_q["B4"] = "COMMERCIAL PARAMETER / LINE ITEM"
    ws_q["C4"] = "VALUE"
    for col in ["B4", "C4"]:
        ws_q[col].fill = navy_fill
        ws_q[col].font = white_bold
        ws_q[col].border = border

    hourly_rate = _safe_float(building_info.get("hourly_rate"), None)
    material_markup = _safe_float(building_info.get("material_markup"), None)
    vat_rate = _safe_float(building_info.get("vat_rate"), None)
    site_fee = _safe_float(building_info.get("site_fee"), 0.0)

    quote_rows = [
        ("Joiner Hourly Rate (\u00a3/hr)", hourly_rate, GBP_FMT, True),
        ("Material Markup (%)", material_markup, "0.0%", True),
        ("UK VAT Rate (%)", vat_rate, "0.0%", True),
        ("", "", None, False),
        ("Total Estimated Joinery Hours", "=Executive_Dashboard!C18", "0.00", False),
        # Exact minutes / 60 * hourly_rate avoids double-rounding drift
        ("Total Joinery Labour Cost (\u00a3)", f"=ROUND((SUM(Carpenter_Schedule!J5:J{carp_max_row})/60)*C5, 2)", GBP_FMT, False),
        # Driven directly from Material_Breakdown!F so manual trade prices always flow into the quote
        ("Base Material Cost (\u00a3)", f"=SUM(Material_Breakdown!F5:F{mb_max_row})", GBP_FMT, False),
        ("Material Total with Markup (\u00a3)", "=ROUND(C11*(1+C6), 2)", GBP_FMT, False),
        ("Site Setup / Admin Fee (GBP)", site_fee, GBP_FMT, True),
        ("NET QUOTE SUBTOTAL (Excl. VAT)", f'=IF({qa_block_expr}, "QUOTE BLOCKED", ROUND(C10+C12+C13, 2))', GBP_FMT, False),
        ("UK VAT Amount (\u00a3)", f'=IF({qa_block_expr}, "QUOTE BLOCKED", IF(C17="VAT", ROUND(C14*C7, 2), 0))', GBP_FMT, False),
        ("GROSS CLIENT QUOTE (Incl. VAT)", f'=IF({qa_block_expr}, "QUOTE BLOCKED — REVIEW / PRICE ITEMS", ROUND(C14+C15, 2))', GBP_FMT, False),
        ("VAT / DRC / Non-VAT Treatment (not CIS)", safe_excel_text(building_info.get("vat_treatment"), ""), "General", True),
    ]
    for offset, (label, val, num_fmt, is_input) in enumerate(quote_rows):
        r = 5 + offset
        if not label:
            continue
        c_lbl = ws_q.cell(r, 2, label)
        c_val = ws_q.cell(r, 3, val)
        c_lbl.font = bold_font if r >= 14 or is_input else reg_font
        c_val.font = (warn_font if (r >= 14 and has_unmapped_any) else (bold_font if r >= 14 or is_input else reg_font))
        c_lbl.border = border
        c_val.border = border
        c_lbl.protection = locked
        c_val.protection = unlocked if is_input else locked
        if num_fmt:
            c_val.number_format = num_fmt
        if is_input:
            c_val.fill = yellow_fill
        elif r >= 14 and has_unmapped_any:
            c_lbl.fill = p1_fill
            c_val.fill = p1_fill
        elif r in [14, 16]:
            c_lbl.fill = light_fill
            c_val.fill = light_fill

    # Dynamic conditional formatting for banner & blocked totals
    ws_q.conditional_formatting.add(
        "B3:C3",
        FormulaRule(formula=[f"{unpriced_expr}>0"], fill=p1_fill, font=warn_font),
    )
    ws_q.conditional_formatting.add(
        "B3:C3",
        FormulaRule(formula=[f"NOT({qa_block_expr})"], fill=p3_fill, font=ok_font),
    )
    ws_q.conditional_formatting.add(
        "B14:C16",
        FormulaRule(formula=[f"{unpriced_expr}>0"], fill=p1_fill, font=warn_font),
    )
    ws_q.conditional_formatting.add(
        "B14:C16",
        FormulaRule(formula=[f"NOT({qa_block_expr})"], fill=light_fill, font=bold_font),
    )

    ws_q.column_dimensions["B"].width = 44
    ws_q.column_dimensions["C"].width = 38
    dv_rate = DataValidation(type="decimal", operator="between", formula1="0.01", formula2="500", allow_blank=False)
    dv_pct = DataValidation(type="decimal", operator="between", formula1="0", formula2="1", allow_blank=False)
    dv_vat = DataValidation(type="decimal", operator="between", formula1="0", formula2="0.5", allow_blank=False)
    dv_fee = DataValidation(type="decimal", operator="between", formula1="0", formula2="50000", allow_blank=False)
    ws_q.add_data_validation(dv_rate)
    ws_q.add_data_validation(dv_pct)
    ws_q.add_data_validation(dv_vat)
    ws_q.add_data_validation(dv_fee)
    dv_rate.add(ws_q["C5"])
    dv_pct.add(ws_q["C6"])
    dv_vat.add(ws_q["C7"])
    dv_fee.add(ws_q["C13"])
    dv_tax = DataValidation(type="list", formula1='"VAT,DRC,Non-VAT"', allow_blank=True)
    ws_q.add_data_validation(dv_tax)
    dv_tax.add(ws_q["C17"])

    ws_q["B18"] = "Estimator QA Sign-Off (Type APPROVED to clear QA flags)"
    ws_q["B18"].font = bold_font
    ws_q["B18"].border = border
    ws_q["B18"].protection = locked
    ws_q["C18"] = "PENDING" if needs_review_flag else "APPROVED"
    ws_q["C18"].font = warn_font if needs_review_flag else ok_font
    ws_q["C18"].fill = yellow_fill if needs_review_flag else p3_fill
    ws_q["C18"].border = border
    ws_q["C18"].alignment = Alignment(horizontal="center")
    ws_q["C18"].protection = unlocked
    ws_q.protection.sheet = True

    # =========================================================================
    # TAB 5: Material_Breakdown (Source of Truth for BoM, Schedule & Quote)
    # =========================================================================
    ws_mb = wb.create_sheet("Material_Breakdown")
    ws_mb["A2"] = "DOOR-BY-DOOR MATERIAL LINE-ITEM BREAKDOWN (ENTER MANUAL TRADE PRICES IN COL E)"
    ws_mb["A2"].font = title_font

    mb_headers = ["Door ID", "Material / Ironmongery", "Unit", "Qty", "Unit Cost (\u00a3)", "Line Total (\u00a3)", "Row Ref"]
    for c_idx, h in enumerate(mb_headers, start=1):
        cell = ws_mb.cell(4, c_idx, h)
        cell.fill = blue_fill
        cell.font = white_bold
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
        cell.protection = locked

    for idx, (d_id, m_name, m_unit, m_qty, m_cost, is_unm, row_uid) in enumerate(breakdown_rows):
        r = 5 + idx
        c1 = ws_mb.cell(r, 1, d_id)
        c2 = ws_mb.cell(r, 2, m_name)
        c3 = ws_mb.cell(r, 3, m_unit)
        c4 = ws_mb.cell(r, 4, m_qty)
        c5 = ws_mb.cell(r, 5, m_cost)
        # Guarded line total: rejects negative or non-numeric manual entries cleanly
        c6 = ws_mb.cell(r, 6, f"=IF(AND(ISNUMBER(D{r}),ISNUMBER(E{r}),D{r}>0,E{r}>0), ROUND(D{r}*E{r}, 2), 0)")
        c7 = ws_mb.cell(r, 7, row_uid)

        c5.number_format = GBP_FMT
        c6.number_format = GBP_FMT
        c4.protection = locked
        c5.protection = unlocked
        for c_cell in (c1, c2, c3, c6, c7):
            c_cell.protection = locked
        for c_cell in (c1, c2, c3, c4, c5, c6, c7):
            c_cell.font = warn_font if is_unm else reg_font
            c_cell.border = border
            if is_unm:
                c_cell.fill = p1_fill

    # Dynamic conditional formatting so entering a positive price clears the red highlight automatically
    if breakdown_rows:
        last_mb = 4 + len(breakdown_rows)
        ws_mb.conditional_formatting.add(
            f"A5:G{last_mb}",
            FormulaRule(
                formula=["AND(ISNUMBER($D5),$D5>0,OR(NOT(ISNUMBER($E5)),$E5<=0))"],
                fill=p1_fill,
                font=warn_font,
            ),
        )
        ws_mb.conditional_formatting.add(
            f"A5:G{last_mb}",
            FormulaRule(
                formula=["AND(ISNUMBER($D5),$D5>0,ISNUMBER($E5),$E5>0)"],
                fill=white_fill,
                font=reg_font,
            ),
        )

    for idx, w in enumerate([20, 58, 14, 10, 16, 16, 10], start=1):
        ws_mb.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w
    ws_mb.auto_filter.ref = f"A4:G{4 + len(breakdown_rows)}"
    ws_mb.protection.autoFilter = False
    ws_mb.protection.sheet = True

    wb.save(output_path)


class _NumberedCanvas(rl_canvas.Canvas):
    """Adds 'Page X of Y' footer to every page of the pre-work PDF."""

    def __init__(self, *args, jurisdiction=None, **kwargs):
        self._jurisdiction = jurisdiction
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_page_number(num_pages)
            super().showPage()
        super().save()

    def _draw_page_number(self, page_count: int):
        # Match the static tender-pack footer exactly: Line 1 is drawn above Line 2.
        self.saveState()
        width = self._pagesize[0]
        footer_lines = simpleSplit(stage1_boundary_text(getattr(self, "_jurisdiction", None)), "Helvetica", 6.2, width - 115)
        self.setFont("Helvetica", 6.2)
        self.setFillColor(colors.HexColor("#475569"))
        y = 16 + (len(footer_lines[:6]) - 1) * 7
        for line in footer_lines[:6]:
            self.drawString(20, y, line)
            y -= 7
        self.setFont("Helvetica", 7)
        self.setFillColor(colors.HexColor("#64748B"))
        self.drawRightString(width - 20, 9, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def generate_prework_pdf(building_info: dict, doors: list, output_path: str, client_schedule_sha256: str | None = None):
    doc = SimpleDocTemplate(
        output_path,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=62,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("TitleStyle", parent=styles["Heading1"], fontSize=14, textColor=colors.HexColor("#1B365D"), spaceAfter=3)
    sub_style = ParagraphStyle("SubStyle", parent=styles["Normal"], fontSize=8.8, leading=11.5, textColor=colors.HexColor("#2C5282"), spaceAfter=6)
    notice_style = ParagraphStyle("NoticeStyle", parent=styles["Normal"], fontSize=8, leading=10.5, textColor=colors.HexColor("#475569"), spaceAfter=8)
    warn_banner_style = ParagraphStyle("WarnBannerStyle", parent=styles["Normal"], fontSize=8.4, leading=11, textColor=colors.HexColor("#991B1B"), fontName="Helvetica-Bold")
    cell_style = ParagraphStyle("CellStyle", parent=styles["Normal"], fontSize=7.8, leading=10)
    head_style = ParagraphStyle("HeadStyle", parent=styles["Normal"], fontSize=8.2, leading=10, textColor=colors.white, fontName="Helvetica-Bold")
    kpi_head_style = ParagraphStyle("KpiHeadStyle", parent=styles["Normal"], fontSize=8.0, leading=10, textColor=colors.white, fontName="Helvetica-Bold", alignment=1)
    kpi_val_style = ParagraphStyle("KpiValStyle", parent=styles["Normal"], fontSize=8.2, leading=10.5, textColor=colors.HexColor("#0F172A"), fontName="Helvetica-Bold", alignment=1)

    clean_site = safe_plain_text(building_info.get("building_name"), "Commercial Site").lstrip("–-— ").strip() or "Commercial Site"
    client_raw = safe_plain_text(building_info.get("client_company"), "Commercial Client")
    contractor_clean = clean_contractor_name(building_info.get("contractor_company", ""), client_raw)
    contractor_esc = escape(contractor_clean)
    client_esc = escape(client_raw)
    building_esc = escape(clean_site)
    date_esc = escape(safe_plain_text(building_info.get("survey_date"), ""))
    std_esc = escape(safe_plain_text(
        building_info.get("estimate_reference_standard") or building_info.get("standard_version"), "BS 8214:2026"
    ))
    survey_std_esc = escape(safe_plain_text(
        building_info.get("survey_standard"), "Not stated in supplied survey — manual confirmation required"
    ))

    # Detect unpriced/unmapped items and review flags for PDF/Excel parity
    unmapped_count = 0
    total_labour_mins = 0
    for d in doors:
        total_labour_mins += max(0, _safe_int(d.get("labour_mins", 0), 0))
        for m in get_door_materials(d):
            if m["is_unmapped"] or m["unit_cost_gbp"] <= 0:
                unmapped_count += 1
    total_labour_hrs = round(total_labour_mins / 60.0, 2)

    needs_review = _parse_bool(building_info.get("needs_review", False)) or unmapped_count > 0
    review_reasons = building_info.get("review_reasons") or []

    elements = [
        Paragraph("SURVEY-BASED FIRE DOOR REMEDIATION SCHEDULE & STAGE 1 DESKTOP ESTIMATE", title_style),
        Paragraph(
            f"<b>Prepared by:</b> {contractor_esc} | <b>Client:</b> {client_esc} | <b>Site:</b> {building_esc} | "
            f"<b>Survey / Report Date:</b> {date_esc} | <b>Survey Standard:</b> {survey_std_esc} | <b>Estimate Reference:</b> {std_esc}",
            sub_style,
        ),
        Paragraph(
            "<i>Desktop Estimating Aid: Generated from client-supplied survey records. Not a physical inspection, fire risk assessment, or compliance certificate. "
            "Technical compatibility and final scope require competent-person on-site verification.</i>",
            notice_style,
        ),
        Paragraph(
            f"<b>Output SHA-256 (client schedule):</b> {escape(safe_plain_text(client_schedule_sha256 or building_info.get('output_xlsx_sha256'), 'Not calculated'))}",
            notice_style,
        ),
        Paragraph(
            "<b>Status counts:</b> "
            + " &nbsp; | &nbsp; ".join([
                f"PASS: {_safe_int(building_info.get('passed_count', 0), 0)}",
                f"FAIL: {len(doors)}",
                f"NO ACCESS: {_safe_int(building_info.get('no_access_count', 0), 0)}",
                f"NOT INSPECTED: {_safe_int(building_info.get('not_inspected_count', 0), 0)}",
                f"EXCLUDED: {_safe_int(building_info.get('excluded_count', 0), 0)}",
            ]),
            notice_style,
        ),
    ]

    if needs_review:
        banner_parts = []
        if unmapped_count > 0:
            banner_parts.append(
                f"QUOTE BLOCKED — ESTIMATOR REVIEW REQUIRED: {unmapped_count} bespoke/unpriced material line item(s) "
                "require manual trade pricing in the companion Excel workbook (Material_Breakdown tab) before issuing a commercial quote."
            )
        else:
            banner_parts.append("ESTIMATOR REVIEW REQUIRED BEFORE CLIENT ISSUE.")
        if review_reasons:
            reasons_txt = "; ".join(safe_plain_text(r, "") for r in review_reasons if safe_plain_text(r, ""))
            if reasons_txt:
                banner_parts.append(f"Flags: {reasons_txt}")
        banner_tbl = Table(
            [[Paragraph(escape(" ".join(banner_parts)), warn_banner_style)]],
            colWidths=[800],
        )
        banner_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEE2E2")),
            ("BOX", (0, 0), (-1, -1), 1.0, colors.HexColor("#DC2626")),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        elements.extend([banner_tbl, Spacer(1, 8)])

    total_d = _safe_int(building_info.get("total_doors_surveyed", len(doors)), len(doors))
    surveyed_label = format_surveyed_label(total_d, building_info.get("total_doorsets_declared"))
    fail_d = len(doors)
    no_access_d = _safe_int(building_info.get("no_access_count", 0), 0)
    excluded_d = _safe_int(building_info.get("excluded_count", 0), 0)
    pass_d = _safe_int(building_info.get("passed_count", 0), 0)
    p1_count = sum(1 for d in doors if "Critical" in str(d.get("priority", "")) or "High" in str(d.get("priority", "")))

    kpi_headers = [
        "Total Surveyed", "Marked PASS", "Active Scope", "No Access",
        "Excluded (Hold/M&E)", "Critical / High", "Est. Labour (Hrs)", "Reference Standard"
    ]
    kpi_vals = [
        surveyed_label, str(pass_d), str(fail_d), str(no_access_d),
        str(excluded_d), str(p1_count), f"{total_labour_hrs:.2f}",
        safe_plain_text(building_info.get("standard_version"), "BS 8214:2026"),
    ]

    kpi_table = Table(
        [
            [Paragraph(escape(h), kpi_head_style) for h in kpi_headers],
            [Paragraph(escape(v), kpi_val_style) for v in kpi_vals],
        ],
        colWidths=[105, 62, 68, 60, 102, 85, 83, 235],
    )
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B365D")),
        ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#EDF2F7")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E0")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.extend([kpi_table, Spacer(1, 10)])

    headers = ["Door ID", "Floor", "Rating", "Recorded Defect (Page Ref)", "Required BS 8214 Remedial Works", "Proposed Materials", "Priority", "Site Evidence"]
    table_data = [[Paragraph(h, head_style) for h in headers]]
    for d in doors:
        door_id_raw = safe_plain_text(d.get("door_id"), "Unknown")
        defect_raw = safe_plain_text(d.get("defect"), "Unspecified defect")
        door_id_esc = escape(door_id_raw)
        floor_esc = escape(safe_plain_text(d.get("floor"), "Unknown"))
        rating_esc = escape(safe_plain_text(d.get("rating"), "Unknown"))
        defect_esc = escape(defect_raw)
        remedial_esc = escape(safe_plain_text(d.get("remedial_action"), "MANUAL REVIEW REQUIRED"))
        priority_esc = escape(safe_plain_text(d.get("priority") or d.get("priority_text"), "Not stated"))
        page_tag = escape(f" (p.{d.get('source_page')})") if d.get("source_page") else ""

        mats = get_door_materials(d)
        if mats:
            part_html = "<br/>".join(f"• {escape(str(m['qty']))}x {escape(m['part_needed'])}" for m in mats)
        else:
            fallback_mat = safe_plain_text(d.get("materials_summary") or d.get("part_needed"), "Labour Only")
            part_html = escape(fallback_mat)

        evidence_html = "Photo evidence not supplied"

        table_data.append([
            Paragraph(door_id_esc, cell_style),
            Paragraph(floor_esc, cell_style),
            Paragraph(rating_esc, cell_style),
            Paragraph(f"{defect_esc}{page_tag}", cell_style),
            Paragraph(remedial_esc, cell_style),
            Paragraph(part_html, cell_style),
            Paragraph(priority_esc, cell_style),
            Paragraph(evidence_html, cell_style),
        ])

    if not doors:
        table_data.append([
            Paragraph("None", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("No active remedial defects recorded.", cell_style),
            Paragraph("No carpentry remedial works required.", cell_style),
            Paragraph("None", cell_style),
            Paragraph("PASS", cell_style),
            Paragraph("N/A", cell_style),
        ])
    main_table = Table(table_data, colWidths=[65, 58, 42, 150, 175, 130, 58, 67], repeatRows=1, splitInRow=1)
    main_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2C5282")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E0")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    elements.append(main_table)

    passed_ids = building_info.get("passed_ids") or []
    if passed_ids:
        pass_text = escape(", ".join(str(x) for x in passed_ids))
        elements.extend([
            Spacer(1, 8),
            Paragraph(f"<b>Survey Marked PASS (No Remedial Scope Listed):</b> {pass_text}", sub_style),
        ])

    no_access_ids = building_info.get("no_access_ids") or []
    if no_access_ids:
        na_text = escape(", ".join(str(x) for x in no_access_ids))
        elements.extend([
            Spacer(1, 5),
            Paragraph(f"<b>No Access Doors (Re-Booking Required):</b> {na_text}", sub_style),
        ])

    excluded_list = building_info.get("excluded_doors") or []
    if excluded_list:
        excl_text = "; ".join(
            f"{escape(safe_plain_text(e.get('door_id'), 'Unknown'))} "
            f"({escape(safe_plain_text(e.get('rating'), 'Unknown'))}): "
            f"{escape(safe_plain_text(e.get('reason'), 'Excluded'))}"
            for e in excluded_list
        )
        elements.extend([
            Spacer(1, 5),
            Paragraph(f"<b>Quarantined / Out-of-Scope Doors (Excluded from Carpentry Quote):</b> {excl_text}", sub_style),
        ])

    # Full survey-status ledger: priced schedule still exposes every surveyed door,
    # not only failed/remedial rows.
    status_records = list(building_info.get("all_status_records") or [])
    if status_records:
        status_labels = {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS",
                         "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}
        status_data = [[Paragraph(escape(v), head_style) for v in
                        ["Door ID", "Floor / Location", "Rating", "Status", "Recorded Finding", "Proposed Action", "Page"]]]
        for record in sorted(status_records, key=lambda x: (int(x.get("source_page") or x.get("page") or 0), str(x.get("door_id") or ""))):
            raw_status = str(record.get("status") or "").strip().lower()
            status = status_labels.get(raw_status, "FAIL")
            action = (record.get("remedial_action") or record.get("required_works") or "Specification required"
                      if status == "FAIL" else
                      ("Safety hold — competent assessment required" if status == "EXCLUDED" and record.get("hazard_hold")
                       else "Outside agreed fire-door scope" if status == "EXCLUDED"
                       else "No remedial action recorded"))
            status_data.append([
                Paragraph(escape(safe_plain_text(record.get("door_id"), "Unknown")), cell_style),
                Paragraph(escape(safe_plain_text(record.get("floor") or record.get("location"), "Not supplied")), cell_style),
                Paragraph(escape(safe_plain_text(record.get("rating"), "Not supplied")), cell_style),
                Paragraph(escape(status), cell_style),
                Paragraph(escape(safe_plain_text(record.get("defect") or record.get("findings") or record.get("reason"), "")), cell_style),
                Paragraph(escape(safe_plain_text(action, "Not supplied")), cell_style),
                Paragraph(escape(str(record.get("source_page") or record.get("page") or "")), cell_style),
            ])
        elements.extend([
            Spacer(1, 10),
            Paragraph("<b>Complete Survey Door Status Register</b>", sub_style),
            Table(status_data, colWidths=[55, 95, 55, 65, 170, 300, 45], repeatRows=1, splitInRow=1),
        ])

    quote_totals = building_info.get("quote_totals")
    if isinstance(quote_totals, dict) and all(
        quote_totals.get(key) not in (None, "") for key in ("net_total_gbp", "vat_total_gbp", "gross_total_gbp")
    ):
        try:
            net_total = Decimal(str(quote_totals["net_total_gbp"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            vat_total = Decimal(str(quote_totals["vat_total_gbp"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            gross_total = Decimal(str(quote_totals["gross_total_gbp"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if all(value.is_finite() and value >= 0 for value in (net_total, vat_total, gross_total)) and net_total + vat_total == gross_total:
                elements.extend([
                    Spacer(1, 8),
                    Paragraph("<b>QUOTE TOTALS — QS REVIEW</b>", sub_style),
                    Paragraph(
                        f"<b>Net:</b> £{net_total:,.2f} &nbsp; | &nbsp; "
                        f"<b>VAT:</b> £{vat_total:,.2f} &nbsp; | &nbsp; "
                        f"<b>Gross:</b> £{gross_total:,.2f}",
                        sub_style,
                    ),
                ])
        except (InvalidOperation, TypeError, ValueError):
            pass

    elements.extend([
        Spacer(1, 8),
        Paragraph(
            f"<b>Commercial Exclusions &amp; Scope Notice:</b> Reference Standard: {std_esc}. Valid for 30 days. "
            "Excludes asbestos removal/R&amp;D surveys, M&amp;E/fire alarm interface works, re-decoration, and No-Access re-attendance charges. "
            "Any bespoke or specialist items flagged for manual trade pricing are excluded from the automated gross quote until verified.",
            sub_style,
        ),
    ])
    doc.build(elements, canvasmaker=lambda *args, **kwargs: _NumberedCanvas(*args, jurisdiction=building_info.get("jurisdiction"), **kwargs))



class _QRFooterCanvas(rl_canvas.Canvas):
    """White-label Stage 1 footer and job/output-hash QR code."""
    def __init__(self, *args, jurisdiction=None, **kwargs):
        self._jurisdiction = jurisdiction
        super().__init__(*args, **kwargs)
        self._states = []

    def showPage(self):
        self._states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._states)
        for state in self._states:
            self.__dict__.update(state)
            self._draw_footer(total)
            super().showPage()
        super().save()

    def _draw_footer(self, total_pages: int):
        self.saveState()
        self.setTitle("Client Tender Pack — Stage 1 Desktop Estimating Aid")
        self.setAuthor(_brand_operator_name())
        self.setSubject("Survey-derived tender schedule for contractor QS review")
        width = self._pagesize[0]
        footer_lines = simpleSplit(stage1_boundary_text(getattr(self, "_jurisdiction", None)), "Helvetica", 6.2, width - 115)
        self.setFont("Helvetica", 6.2)
        self.setFillColor(colors.HexColor("#475569"))
        y = 16 + (len(footer_lines[:6]) - 1) * 7
        for line in footer_lines[:6]:
            self.drawString(20, y, line)
            y -= 7
        self.setFont("Helvetica", 7)
        self.drawRightString(width - 20, 9, f"Page {self._pageNumber} of {total_pages}")
        self.restoreState()


class _QRBlock(Flowable):
    """Compact QR code for Job Ref + client schedule SHA-256."""
    def __init__(self, value: str, size: float = 48):
        super().__init__()
        self.size = size
        self.width = size
        self.height = size
        self.widget = QrCodeWidget(value)
        x1, y1, x2, y2 = self.widget.getBounds()
        self.scale_x = size / max(1, x2 - x1)
        self.scale_y = size / max(1, y2 - y1)
        self.drawing = Drawing(x2 - x1, y2 - y1)
        self.drawing.add(self.widget)

    def draw(self):
        self.canv.saveState()
        self.canv.scale(self.scale_x, self.scale_y)
        renderPDF.draw(self.drawing, self.canv, 0, 0)
        self.canv.restoreState()


def generate_client_tender_schedule(building_info: dict, output_path: str):
    """Build a static three-tab HOLD workbook with no prices, formulas or portal links."""
    wb = openpyxl.Workbook()
    summary = wb.active
    summary.title = "QS_Review_Summary"
    schedule = wb.create_sheet("Client_Tender_Schedule")
    actions = wb.create_sheet("QS_Unpriced_Actions")
    title = Font(name="Calibri", size=16, bold=True, color="1B365D")
    header = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body = Font(name="Calibri", size=10, color="1F2937")
    warning = Font(name="Calibri", size=10, bold=True, color="991B1B")
    side = Side(style="thin", color="CBD5E0")
    border = Border(left=side, right=side, top=side, bottom=side)
    labels = {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS",
              "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}
    records = list(building_info.get("all_status_records") or [])
    records.sort(key=lambda item: (
        int(item.get("source_page") or item.get("page") or 0),
        natural_door_id_sort_key(item.get("door_id")),
    ))
    counts = {label: 0 for label in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED")}
    for rec in records:
        label = labels.get(str(rec.get("status") or "").lower())
        if label:
            counts[label] += 1

    # Tab 1 — internal QS review summary. Keep this strictly non-commercial.
    summary.sheet_view.showGridLines = False
    summary.merge_cells("A1:F1")
    summary["A1"] = "QS REVIEW SUMMARY — STATIC HOLD / NON-PRICED"
    summary["A1"].font = title
    metadata = [
        ("Job ID", safe_excel_text(building_info.get("job_id"), "Not supplied")),
        ("Site", safe_excel_text(building_info.get("building_name"), "Not supplied")),
        ("Client", safe_excel_text(building_info.get("client_company"), "Not supplied")),
        ("Survey Date", safe_excel_text(building_info.get("survey_date") or building_info.get("estimate_date"), "Not supplied")),
        ("Release State", safe_excel_text(building_info.get("release_state") or "HOLD", "HOLD")),
    ]
    for row in metadata:
        summary.append(list(row))
    summary.append(["Door Status Counts", "Count"])
    for label in ("Total Surveyed", "PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED"):
        count = len(records) if label == "Total Surveyed" else counts[label]
        summary.append([label, count])
    summary.append(["HOLD / CONTRADICTION / REVIEW REASONS"])
    reasons = []
    for key in ("review_reasons", "hold_reasons", "processing_warnings"):
        value = building_info.get(key) or []
        if isinstance(value, str):
            value = [value]
        if isinstance(value, (list, tuple)):
            reasons.extend(safe_plain_text(item, "") for item in value if safe_plain_text(item, ""))
    if building_info.get("needs_review"):
        reasons.append("Manual QS review is required before release.")
    if building_info.get("hold_no_rate"):
        reasons.append("No approved customer rate profile supplied; commercial output remains on hold.")
    for rec in records:
        door_id = safe_plain_text(rec.get("door_id"), "Unknown")
        status = str(rec.get("status") or "").lower()
        rating = safe_plain_text(rec.get("rating"), "")
        materials = rec.get("materials") if isinstance(rec.get("materials"), list) else []
        findings = safe_plain_text(rec.get("defect") or rec.get("findings") or rec.get("reason"), "")
        action = safe_plain_text(rec.get("remedial_action") or rec.get("required_works"), "")
        blob = " ".join([findings, action] + [
            safe_plain_text(m.get("part_needed") or m.get("custom_description"), "")
            for m in materials if isinstance(m, dict)
        ]).casefold()
        if status == "fail" and (rec.get("is_unmapped") or any(isinstance(m, dict) and m.get("is_unmapped") for m in materials)):
            reasons.append(f"Door {door_id}: unmapped material/specification requires customer-confirmed mapping.")
        if status == "fail" and not rating:
            reasons.append(f"Door {door_id}: fire rating is missing and requires competent confirmation.")
        if status == "fail" and (rec.get("quantity_unresolved") or rec.get("unquantified_scope") or any(isinstance(m, dict) and m.get("qty") in (None, "", 0, "0") for m in materials)):
            reasons.append(f"Door {door_id}: remedial scope/quantity remains unquantified.")
        if status == "fail" and any(term in blob for term in ("bespoke", "doorset replacement", "replace complete doorset", "specialist doorset")):
            reasons.append(f"Door {door_id}: bespoke doorset replacement requires a project-specific specification.")
        if status == "pass" and (rec.get("pass_defect_contradiction") or rec.get("status_contradiction") or any(term in blob for term in ("defective", "damaged", "failed", "faulty", "disconnected", "not latch", "broken", "cracked"))):
            reasons.append(f"Door {door_id}: PASS status conflicts with recorded defect/action and must be reconciled.")
    reasons = list(dict.fromkeys(reasons))
    if not reasons:
        reasons = ["Static non-priced HOLD review; verify unresolved door-level actions below."]
    for reason in reasons:
        summary.append([safe_excel_text(reason)])
    for row in summary.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
            if cell.row in (1, 7, 14):
                cell.font = header
                cell.fill = PatternFill("solid", fgColor="2C5282")
            else:
                cell.font = body
    for col, width in {"A": 42, "B": 48, "C": 22, "D": 22, "E": 22, "F": 22}.items():
        summary.column_dimensions[col].width = width
    summary.freeze_panes = "A7"

    # Tab 2 — preserve the established ten-column client-safe schedule contract.
    schedule.sheet_view.showGridLines = False
    schedule.merge_cells("A1:J1")
    schedule["A1"] = _brand_operator_name()
    schedule["A1"].font = title
    schedule.merge_cells("A2:J2")
    schedule["A2"] = "CLIENT TENDER SCHEDULE — FOR CONTRACTOR QS REVIEW"
    schedule["A2"].font = title
    schedule.merge_cells("A3:J3")
    if building_info.get("is_trial"):
        schedule["A3"] = "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION"
        schedule["A3"].font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        schedule["A3"].fill = PatternFill("solid", fgColor="B91C1C")
        schedule["A3"].alignment = Alignment(horizontal="center", vertical="center")
        schedule.row_dimensions[3].height = 26
    schedule.append(["Job Ref", safe_excel_text(building_info.get("job_id"), "Not supplied"),
                     "Estimate Date", safe_excel_text(building_info.get("estimate_date"), "Not supplied"),
                     "Site", safe_excel_text(building_info.get("building_name"), "Not supplied"),
                     "Client", safe_excel_text(building_info.get("client_company"), "Not supplied"),
                     "Survey Standard", safe_excel_text(building_info.get("estimate_reference_standard") or building_info.get("standard_version"), "Not stated")])
    schedule.append(["Status Counts", f"PASS {counts['PASS']}", f"FAIL {counts['FAIL']}",
                     f"NO ACCESS {counts['NO ACCESS']}", f"NOT INSPECTED {counts['NOT INSPECTED']}",
                     f"EXCLUDED {counts['EXCLUDED']}"])
    headers = [
        "Door ID", "Full Location (Floor + Room)", "Fire Rating", "Status",
        "Recorded finding / observation", "Indicative remedial action (for QS review)",
        "Line item / specification status", "Priority", "Source Page", "Safety / access note",
    ]
    schedule.append(headers)
    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    for rec in records:
        raw_status = str(rec.get("status") or ("fail" if str(rec.get("door_id")) in failed_ids else "unknown")).lower()
        status = labels.get(raw_status, "EXCLUDED" if rec.get("reason") else "FAIL")
        if status == "FAIL":
            action = rec.get("remedial_action") or rec.get("required_works") or "Indicative action — specification not supplied"
        elif status == "EXCLUDED":
            action = ("Safety hold — do not disturb; refer for competent assessment" if rec.get("hazard_hold")
                      else "Outside agreed fire-door scope; excluded from remedial pricing")
        else:
            action = safe_plain_text(rec.get("required_works") or rec.get("remedial_action"), "No remedial action recorded") if status == "PASS" else "No remedial action recorded"
        note = {"NO ACCESS": "Re-attendance / access required",
                "NOT INSPECTED": "Inspection not undertaken; no defect inferred",
                "EXCLUDED": "Quarantined / excluded from active remedial scope"}.get(status, "")
        line_item = "UNMAPPED — spec required" if status == "FAIL" and rec.get("is_unmapped") else ""
        schedule.append([
            safe_excel_text(rec.get("door_id"), "Unknown"),
            safe_excel_text(rec.get("floor") or rec.get("location"), "Not supplied"),
            safe_excel_text(rec.get("rating"), "Not supplied"),
            status,
            safe_excel_text(rec.get("defect") or rec.get("findings") or rec.get("reason"), ""),
            safe_excel_text(action + (" (customer rate/labour time required)" if status == "FAIL" and rec.get("is_unmapped") else "")),
            safe_excel_text(line_item),
            safe_excel_text(rec.get("priority") or rec.get("priority_text"), "Not stated"),
            rec.get("source_page") or rec.get("page"),
            safe_excel_text(note),
        ])
    for cell in schedule[6]:
        cell.font = header
        cell.fill = PatternFill("solid", fgColor="2C5282")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    for row in schedule.iter_rows(min_row=7, max_row=schedule.max_row, min_col=1, max_col=10):
        for cell in row:
            cell.font = body
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
    for idx, width in enumerate([13, 27, 13, 17, 42, 44, 28, 16, 12, 42], 1):
        schedule.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    disclaimer_row = schedule.max_row + 2
    schedule.merge_cells(start_row=disclaimer_row, start_column=1, end_row=disclaimer_row, end_column=10)
    schedule.cell(disclaimer_row, 1, stage1_boundary_text(building_info.get("jurisdiction")))
    schedule.cell(disclaimer_row, 1).font = Font(name="Calibri", size=9, italic=True, color="475569")
    schedule.cell(disclaimer_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    schedule.row_dimensions[disclaimer_row].height = 60
    schedule.freeze_panes = "A7"
    schedule.auto_filter.ref = f"A6:J{max(6, disclaimer_row - 2)}"

    # Tab 3 — complete door-level triage plus all job-level HOLD/review reasons.
    actions.sheet_view.showGridLines = False
    actions.append(["Door ID", "Status", "Fire Rating", "Unresolved item / QS action", "Source Page"])
    action_rows = []
    action_keys = set()
    defect_terms = ("defective", "damaged", "failed", "faulty", "missing", "disconnected", "not latch",
                    "not close", "broken", "cracked", "leak", "unserviceable", "out of tolerance")

    def add_action(door_id, status, rating, reason, source_page="—"):
        reason_text = safe_plain_text(reason, "")
        door_text = safe_plain_text(door_id, "Unknown")
        key = (door_text.casefold(), reason_text.casefold())
        if not reason_text or key in action_keys:
            return
        action_keys.add(key)
        action_rows.append([door_text, status, rating or "Not supplied", reason_text, source_page or "—"])

    for rec in records:
        door_id = safe_plain_text(rec.get("door_id"), "Unknown")
        raw_status = str(rec.get("status") or "").lower()
        status = labels.get(raw_status, "REVIEW")
        rating = safe_plain_text(rec.get("rating"), "")
        materials = rec.get("materials") if isinstance(rec.get("materials"), list) else []
        findings = safe_plain_text(rec.get("defect") or rec.get("findings") or rec.get("reason"), "")
        action = safe_plain_text(rec.get("remedial_action") or rec.get("required_works"), "")
        text_blob = " ".join([findings, action] + [
            safe_plain_text(m.get("part_needed") or m.get("custom_description"), "")
            for m in materials if isinstance(m, dict)
        ])
        low = text_blob.casefold()
        reasons_for_door = []

        if status == "FAIL" and (rec.get("is_unmapped") or any(isinstance(m, dict) and m.get("is_unmapped") for m in materials)):
            reasons_for_door.append("Unmapped material/specification — obtain customer-confirmed SKU or written trade specification.")
        if status == "FAIL" and not rating:
            reasons_for_door.append("Fire rating missing — confirm rating from competent source before remedial specification.")
        if status == "FAIL" and (rec.get("quantity_unresolved") or rec.get("unquantified_scope") or any(isinstance(m, dict) and m.get("qty") in (None, "", 0, "0") for m in materials)):
            reasons_for_door.append("Scope / quantity not quantified — QS to confirm measured quantity and unit.")
        if status == "FAIL" and any(term in low for term in ("bespoke", "doorset replacement", "replace complete doorset", "specialist doorset")):
            reasons_for_door.append("Bespoke doorset replacement — obtain project-specific competent trade specification and quotation.")
        if status == "PASS" and (rec.get("pass_defect_contradiction") or rec.get("status_contradiction") or any(term in low for term in defect_terms)):
            reasons_for_door.append("PASS status conflicts with recorded defect/action — reconcile survey status before release.")
        if status == "EXCLUDED":
            reasons_for_door.append("Excluded door — QS to confirm the exclusion is within the agreed fire-door scope; no remedial pricing.")
        elif status == "NO ACCESS":
            reasons_for_door.append("No access — arrange re-attendance/access and complete the required survey.")
        elif status == "NOT INSPECTED":
            reasons_for_door.append("Not inspected — arrange competent inspection; do not infer condition or remedial scope.")
        elif status == "REVIEW":
            reasons_for_door.append("Unrecognized or missing survey status — QS to reconcile the record before release.")
        if status == "FAIL" and not reasons_for_door:
            reasons_for_door.append("Failed door — QS to confirm remedial scope and customer-approved specification before release.")
        if rec.get("requires_qs_review") and not reasons_for_door:
            reasons_for_door.append("Explicit QS review flag — resolve the recorded survey/commercial ambiguity.")

        for reason in reasons_for_door:
            add_action(door_id, status, rating, reason, rec.get("source_page") or rec.get("page"))

    # Match the exact building-level sources used in QS_Review_Summary.
    job_reasons = []
    for key in ("review_reasons", "hold_reasons", "processing_warnings"):
        value = building_info.get(key) or []
        if isinstance(value, str):
            value = [value]
        if isinstance(value, (list, tuple)):
            job_reasons.extend(safe_plain_text(item, "") for item in value if safe_plain_text(item, ""))
    if building_info.get("needs_review"):
        job_reasons.append("Manual QS review is required before release.")
    if building_info.get("hold_no_rate"):
        job_reasons.append("No approved customer rate profile supplied; commercial output remains on hold.")

    door_reason_text = [row[3].casefold() for row in action_rows]
    for reason in dict.fromkeys(job_reasons):
        normalized = safe_plain_text(reason, "")
        if not normalized:
            continue
        if any(normalized.casefold() in existing or existing in normalized.casefold() for existing in door_reason_text):
            continue
        # Remove monetary values from free-text warnings while preserving the reason.
        normalized = re.sub(r"(?i)(?:£|GBP\s*)\s*\d[\d,]*(?:\.\d{1,2})?", "[amount redacted]", normalized)
        normalized = normalized.replace("£", "")
        add_action("JOB-LEVEL", "HOLD / REVIEW", "", normalized, "—")

    if not action_rows:
        action_rows.append(["—", "CLEAR", "—", "No unpriced remedial actions required", "—"])
    for row in action_rows:
        actions.append([safe_excel_text(value, "") if isinstance(value, str) else value for value in row])
    for cell in actions[1]:
        cell.font = header
        cell.fill = PatternFill("solid", fgColor="2C5282")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    for row in actions.iter_rows(min_row=2, max_row=actions.max_row):
        for cell in row:
            cell.font = warning if cell.column == 4 else body
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
    for col, width in {"A": 14, "B": 14, "C": 16, "D": 92, "E": 14}.items():
        actions.column_dimensions[col].width = width
    actions.freeze_panes = "A2"
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and "£" in cell.value:
                    cell.value = cell.value.replace("£", "")
    wb.properties.title = "Static HOLD — QS Review Summary, Client Tender Schedule and Unpriced Actions"
    wb.properties.creator = _brand_operator_name()
    wb.properties.subject = "Three-tab non-priced HOLD workbook; contractor QS review required"
    wb.save(output_path)

def generate_client_tender_pack_pdf(building_info: dict, output_path: str):
    """Build the white-label client tender PDF without internal QA flags, prices or portal links."""
    records = list(building_info.get("all_status_records") or [])
    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    labels = {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS",
              "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}
    rows = []
    records.sort(key=lambda item: (int(item.get("source_page") or item.get("page") or 0), natural_door_id_sort_key(item.get("door_id"))))
    for rec in records:
        raw_status = str(rec.get("status") or ("fail" if str(rec.get("door_id")) in failed_ids else "unknown")).lower()
        status = labels.get(raw_status, "EXCLUDED" if rec.get("reason") else "FAIL")
        if status == "FAIL":
            action = rec.get("remedial_action") or "Indicative action — specification not supplied"
        elif status == "EXCLUDED":
            action = (
                "Safety hold — do not disturb; refer for competent assessment"
                if rec.get("hazard_hold")
                else "Outside agreed fire-door scope; excluded from remedial pricing"
            )
        else:
            action = "No remedial action recorded"
        rows.append([
            safe_plain_text(rec.get("door_id"), "Unknown"),
            safe_pdf_display_text(rec.get("floor") or rec.get("location"), "Not supplied"),
            safe_plain_text(rec.get("rating"), "Not supplied"),
            status,
            safe_plain_text(rec.get("defect") or rec.get("findings") or rec.get("reason"), ""),
            safe_plain_text(action + (" (customer rate/labour time required)" if status == "FAIL" and rec.get("is_unmapped") else "")),
            "UNMAPPED — spec required" if status == "FAIL" and rec.get("is_unmapped") else "",
            safe_plain_text(rec.get("priority") or rec.get("priority_text"), "Not stated"),
            str(rec.get("source_page") or rec.get("page") or ""),
        ])
    job_id = safe_plain_text(building_info.get("job_id"), "Not supplied")
    estimate_date = safe_plain_text(building_info.get("estimate_date"), datetime.now(timezone.utc).strftime("%d %b %Y"))
    output_hash = safe_plain_text(building_info.get("output_sha256"), "Not calculated")
    counts = {label: sum(1 for row in rows if row[3] == label) for label in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED")}
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("ClientTenderTitle", parent=styles["Title"], fontSize=15, leading=18, textColor=colors.HexColor("#1B365D"), spaceAfter=6)
    normal = ParagraphStyle("ClientTenderNormal", parent=styles["Normal"], fontSize=8, leading=10)
    small = ParagraphStyle("ClientTenderSmall", parent=styles["Normal"], fontSize=7, leading=8)
    head = ParagraphStyle("ClientTenderHead", parent=styles["Normal"], fontSize=7, leading=8, textColor=colors.white, fontName="Helvetica-Bold")
    flow = [
        Paragraph(escape(_brand_operator_name()), title_style),
        Paragraph("CLIENT TENDER PACK — STAGE 1 DESKTOP ESTIMATING AID", title_style),
        Paragraph(f"<b>Job Ref:</b> {escape(job_id)} &nbsp;&nbsp; <b>Estimate Date:</b> {escape(estimate_date)}", normal),
        Paragraph(f"<b>Site:</b> {escape(safe_plain_text(building_info.get('building_name'), 'Not supplied'))} &nbsp;&nbsp; <b>Client:</b> {escape(safe_plain_text(building_info.get('client_company'), 'Not supplied'))}", normal),
        Paragraph(f"<b>Estimate Reference:</b> {escape(safe_plain_text(building_info.get('estimate_reference_standard') or building_info.get('standard_version'), 'Not stated'))}", normal),
        Paragraph(f"<b>Output SHA-256 (client schedule):</b> {escape(output_hash)}", normal),
        Paragraph(" <b>Status counts:</b> " + " &nbsp; | &nbsp; ".join(f"{k}: {v}" for k, v in counts.items()), normal),
        Spacer(1, 5),
        _QRBlock(json.dumps({"job_ref": job_id, "client_schedule_sha256": output_hash}, separators=(",", ":")), 42),
        Spacer(1, 5),
    ]
    headers = ["Door ID", "Full Location", "Fire Rating", "Status", "Recorded finding / observation", "Indicative remedial action (for QS review)", "Line item / specification status", "Priority", "Page"]
    data = [[Paragraph(escape(value), head) for value in headers]]
    for row in rows:
        data.append([Paragraph(escape(str(value)), small) for value in row])
    table = Table(data, colWidths=[48, 90, 55, 62, 135, 170, 120, 62, 40], repeatRows=1, splitInRow=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2C5282")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E0")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    flow.append(table)
    doc = SimpleDocTemplate(
        output_path, pagesize=landscape(A4), leftMargin=18, rightMargin=18,
        topMargin=18, bottomMargin=62, title="Client Tender Pack — Stage 1 Desktop Estimating Aid",
        author=_brand_operator_name(), subject="Survey-derived tender preparation schedule",
    )
    def sample_watermark(canv, _doc):
        if not building_info.get("is_trial"):
            return
        canv.saveState()
        canv.setFillColor(colors.HexColor("#B91C1C"))
        canv.setFillAlpha(0.17)
        canv.setFont("Helvetica-Bold", 24)
        page_width, page_height = landscape(A4)
        canv.translate(page_width / 2, page_height / 2)
        canv.rotate(34)
        canv.drawCentredString(0, 0, "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION")
        canv.restoreState()

    doc.build(flow, onFirstPage=sample_watermark, onLaterPages=sample_watermark, canvasmaker=lambda *args, **kwargs: _QRFooterCanvas(*args, jurisdiction=building_info.get("jurisdiction"), **kwargs))

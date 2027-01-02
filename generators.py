
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
import openpyxl
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.worksheet.datavalidation import DataValidation
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib import colors
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, KeepTogether
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import Flowable
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.lib.utils import simpleSplit
from catalog import CATALOG_VERSION, LAST_VERIFIED_DATE
from app.engine.money import decimal_value, q2

# Register bundled DejaVuSans TrueType fonts for full UK/technical Unicode (£ ≥ ≤ ± – • ▪).
_FONT_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
_REGULAR_CANDIDATES = [_FONT_DIR / "DejaVuSans.ttf", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
_BOLD_CANDIDATES = [_FONT_DIR / "DejaVuSans-Bold.ttf", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]


def _register_pdf_fonts() -> tuple[str, str]:
    reg_name, bold_name = "Helvetica", "Helvetica-Bold"
    for candidate in _REGULAR_CANDIDATES:
        if candidate.is_file():
            try:
                if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("DejaVuSans", str(candidate)))
                reg_name = "DejaVuSans"
                break
            except Exception:
                continue
    for candidate in _BOLD_CANDIDATES:
        if candidate.is_file():
            try:
                if "DejaVuSans-Bold" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("DejaVuSans-Bold", str(candidate)))
                bold_name = "DejaVuSans-Bold"
                break
            except Exception:
                continue
    if reg_name == "DejaVuSans" and bold_name == "Helvetica-Bold":
        bold_name = "DejaVuSans"
    return reg_name, bold_name


PDF_FONT, PDF_FONT_BOLD = _register_pdf_fonts()

# External photo portals are intentionally disabled. Photo evidence must remain source-supplied.
TALLY_BASE_URL = ""

STAGE1_BOUNDARY_TEXT = (
    "Stage 1 Desktop Estimating Aid only. Not a physical fire-door inspection, Fire Risk Assessment (FRA), "
    "BM TRADA/FIRAS certification, or Building Safety Act 2022 compliance sign-off. All schedules, quantities, "
    "and rates require review and written sign-off by the contractor's qualified QS before tender submission."
)

DRC_SECTION_55A_TEXT = (
    "HMRC Domestic Reverse Charge applies (VAT Act 1994, Section 55A / CIS340): "
    "no VAT is charged by the supplier on this estimate; the VAT-registered customer accounts "
    "for 20% reverse-charge VAT where applicable."
)

def stage1_boundary_text(jurisdiction: str | None = None) -> str:
    """Return a jurisdiction-aware Stage 1 limitation without misapplying England-only legislation."""
    value = re.sub(r"[^a-z]+", " ", str(jurisdiction or "England & Wales").casefold()).strip()
    if value in {"england", "england wales", "england and wales", ""}:
        return STAGE1_BOUNDARY_TEXT
    return (
        "Stage 1 Desktop Estimating Aid only. Not a physical fire-door inspection, Fire Risk Assessment (FRA), "
        "BM TRADA/FIRAS certification, or statutory building/fire-safety compliance sign-off under the "
        "applicable national framework. All schedules, quantities, and rates require review and written "
        "sign-off by the contractor's qualified QS before tender submission."
    )


def _brand_operator_name() -> str:
    raw = safe_plain_text(os.getenv("BRAND_OPERATOR_NAME"), "")
    # Never use Gmail profile/display handles as white-label branding.
    return raw or "UK Fire Door Estimating Desk"
GBP_FMT = "\u00a3#,##0.00"
UNMAPPED_LABEL = "Bespoke / Specialist Item — Manual Trade Quote Required"
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FORMULA_PREFIXES = ("=", "+", "-", "@")
_OOXML_TEXT_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]+")
_HOLD_FORBIDDEN_PHRASES_RE = re.compile(
    r"(?i)\b(?:commercial\s+summary|total\s+payable|net\s+total|vat\s+charged)\b"
)


def _scrub_only(val, default: str = "") -> str:
    """Scrub PII at the deliverable boundary; fail closed on scrubber error."""
    raw = safe_plain_text(val, default)
    if not raw or raw == default:
        return raw
    try:
        from app.security.pii_scrubber import scrub_text
        return safe_plain_text(scrub_text(raw), default)
    except Exception:
        return "[REDACTED — SCRUBBER ERROR]"


def make_site_slug(site_name: str, max_len: int = 32) -> str:
    """Build a safe filename slug from the scrubbed site name without postcode or PII noise."""
    raw = _scrub_only(site_name, "Site")
    raw = re.sub(r"\[REDACTED[^\]]*\]", "", raw)
    primary = raw.split(",")[0].strip() or raw
    slug = re.sub(r"[^A-Za-z0-9]+", "_", primary).strip("_")
    return (slug[:max_len].strip("_") or "Site")


def make_short_ref(job_id: str, max_len: int = 10) -> str:
    """Return a clean, readable short ref without chopping the front of job IDs."""
    raw = re.sub(r"(?i)^fd[_-]+", "", str(job_id or "").strip())
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", raw)
    return (cleaned[:max_len] if cleaned else "REF")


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
    """Normalize control/zero-width chars, stray HTML entity semicolons, missing glyphs, and whitespace."""
    if val is None:
        return default
    s = _ZERO_WIDTH_RE.sub("", str(val))
    s = _CTRL_RE.sub(" ", s).replace("■", "▪").strip()
    s = re.sub(r"\b(R&D|M&E);", r"\1", s)
    return s if s else default


def safe_pdf_display_text(val, default: str = "") -> str:
    """Remove only a single Excel escape apostrophe before a formula prefix for PDF display."""
    s = safe_plain_text(val, default)
    if len(s) > 1 and s[0] == "'" and s[1] in _FORMULA_PREFIXES:
        s = s[1:]
    return s.replace("■", "▪")


def natural_door_id_sort_key(value) -> tuple:
    """Case-insensitive natural sort key for mixed and unpadded door identifiers."""
    return tuple(
        (1, int(token)) if token.isdigit() else (0, token.casefold())
        for token in re.split(r"(\d+)", safe_plain_text(value, ""))
        if token
    )


def safe_excel_text(val, default: str = "") -> str:
    """Return clean text for Excel storage without prepending a literal apostrophe.

    Formula-injection protection is enforced at cell-write time via set_safe_text_cell()
    using data_type='s', number_format='@', and OOXML quotePrefix=True.
    """
    return safe_plain_text(val, default)


def set_safe_text_cell(cell, val, default: str = "") -> str:
    """Store exact string verbatim while neutralizing Excel formula execution via quotePrefix."""
    s = safe_plain_text(val, default)
    cell.value = s
    cell.data_type = "s"
    cell.number_format = "@"
    # Keep the OOXML text marker on every text cell, preserving the explicit
    # legacy formula-injection guard for all string cells.
    cell.quotePrefix = True
    return s


def _strip_hold_currency(text: str) -> str:
    """Remove ALL currency symbols, amounts, and forbidden pricing summary labels in HOLD mode."""
    s = safe_plain_text(text, "")
    if not s:
        return ""
    s = re.sub(r"(?i)(?:£|GBP\s*)\s*\d[\d,]*(?:\.\d{1,2})?", "[currency removed — unpriced HOLD]", s)
    s = s.replace("£", "")
    s = re.sub(r"(?i)\bGBP\b", "[currency removed]", s)
    s = _HOLD_FORBIDDEN_PHRASES_RE.sub("[pricing label removed — unpriced HOLD]", s)
    return s


def _scrub_and_strip_hold(val, default: str = "") -> str:
    """Apply PII scrubbing and strict HOLD currency/pricing-label stripping before writing output."""
    s = _scrub_only(val, default)
    return _strip_hold_currency(s)


def _is_ready_deliverable(building_info: dict) -> bool:
    """Strict gate ensuring direct callers cannot render READY outputs from HOLD/incomplete state."""
    state = str(building_info.get("release_state") or "HOLD").upper()
    if state != "READY" or building_info.get("is_trial"):
        return False
    if building_info.get("needs_review") or building_info.get("hold_no_rate") or building_info.get("hold_reasons"):
        return False
    totals = building_info.get("quote_totals")
    if not isinstance(totals, dict):
        return False
    if totals.get("status") not in (None, "REQUOTE_READY"):
        return False
    try:
        net = q2(totals["net_total_gbp"], "net_total")
        vat = q2(totals["vat_total_gbp"], "vat_total")
        gross = q2(totals["gross_total_gbp"], "gross_total")
        if not (net.is_finite() and vat.is_finite() and gross.is_finite()):
            return False
        if net < 0 or vat < 0 or gross < 0:
            return False
        if _r2(net + vat) != _r2(gross):
            return False
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return False
    return True


def _inject_cached_formula_values(xlsx_path: str, cached_map: dict[str, dict[str, str]]) -> None:
    """Write exact Decimal cached <v> values into OOXML formula cells so data_only=True matches AST."""
    if not cached_map:
        return
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ET.register_namespace("", ns_main)
    tmp_path = f"{xlsx_path}.cachetmp"
    def _safe_xml_fromstring(data: bytes) -> ET.Element:
        if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
            raise ValueError("Refusing XML with DTD/ENTITY declaration")
        return ET.fromstring(data)  # nosec B314

    try:
        with zipfile.ZipFile(xlsx_path, "r") as zin:
            wb_root = _safe_xml_fromstring(zin.read("xl/workbook.xml"))
            rels_root = _safe_xml_fromstring(zin.read("xl/_rels/workbook.xml.rels"))
            rid_to_target = {}
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    rid_to_target[rid] = target if target.startswith("xl/") else f"xl/{target}"
            target_to_sheet = {}
            for sh in wb_root.findall(f".//{{{ns_main}}}sheet"):
                name = sh.attrib.get("name")
                rid = sh.attrib.get(f"{{{ns_rel}}}id")
                if name in cached_map and rid in rid_to_target:
                    target_to_sheet[rid_to_target[rid]] = name

            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    raw = zin.read(item.filename)
                    sh_name = target_to_sheet.get(item.filename)
                    if sh_name:
                        sheet_cache = cached_map[sh_name]
                        root = _safe_xml_fromstring(raw)
                        for c_el in root.findall(f".//{{{ns_main}}}c"):
                            ref = c_el.attrib.get("r")
                            if ref in sheet_cache:
                                f_el = c_el.find(f"{{{ns_main}}}f")
                                if f_el is not None:
                                    c_el.attrib.pop("t", None)
                                    v_el = c_el.find(f"{{{ns_main}}}v")
                                    if v_el is None:
                                        v_el = ET.SubElement(c_el, f"{{{ns_main}}}v")
                                    v_el.text = str(sheet_cache[ref])
                        raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                    zout.writestr(item, raw)
        os.replace(tmp_path, xlsx_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def generate_plain_text_email_draft(
    building_info: dict,
    xlsx_filename: str,
    pdf_filename: str,
) -> str:
    """Generate a contractor-facing plain-text email draft with zero Markdown and zero ZIPs.

    Never addresses the end-client and never leaks prices in HOLD or NO_REMEDIALS_REQUIRED mode.
    """
    raw_contractor = _scrub_only(building_info.get("contractor_company"), "")
    if not raw_contractor or raw_contractor.casefold() in {"not stated in survey", "not stated", "unknown", "not supplied"}:
        contractor = "Estimating"
    else:
        contractor = raw_contractor
    site = _scrub_only(building_info.get("building_name"), "the surveyed site")
    job_id = _scrub_only(building_info.get("job_id"), "Not supplied")
    state = str(building_info.get("release_state") or "HOLD").upper()
    survey_date = _scrub_only(building_info.get("survey_date"), "Not stated")
    std_ref = _scrub_only(
        building_info.get("estimate_reference_standard") or building_info.get("standard_version"),
        "BS 8214:2026",
    )
    totals = building_info.get("quote_totals") if isinstance(building_info.get("quote_totals"), dict) else None
    is_ready = _is_ready_deliverable(building_info)
    is_no_remedials = (state == "NO_REMEDIALS_REQUIRED") and not is_ready

    if not is_ready:
        contractor = _strip_hold_currency(contractor) or "Estimating"
        site = _strip_hold_currency(site) or "the surveyed site"
        job_id = _strip_hold_currency(job_id) or "Not supplied"
        survey_date = _strip_hold_currency(survey_date) or "Not stated"
        std_ref = _strip_hold_currency(std_ref) or "BS 8214:2026"
        xlsx_filename = _strip_hold_currency(xlsx_filename)
        pdf_filename = _strip_hold_currency(pdf_filename)

    lines = [
        f"Dear {contractor} Team,",
        "",
        f"Please find attached two separate files for job reference {job_id} ({site}, Survey Date: {survey_date}, Reference: {std_ref}):",
        f"1. {xlsx_filename}",
        f"2. {pdf_filename}",
        "",
        "These files are provided separately (not compressed in a ZIP archive) for your internal QS review prior to any client submission.",
        "",
    ]
    if is_ready and totals is not None:
        net_d = q2(totals["net_total_gbp"], "email_net_total")
        vat_d = q2(totals["vat_total_gbp"], "email_vat_total")
        gross_d = q2(totals["gross_total_gbp"], "email_gross_total")
        vat_mode = str(totals.get("vat_treatment") or building_info.get("vat_treatment") or "standard").lower()
        lines.extend([
            "Status: READY FOR CONTRACTOR QS REVIEW",
            f"Net Total: £{net_d:,.2f}",
            f"VAT Charged: £{vat_d:,.2f}",
            f"Total Payable: £{gross_d:,.2f}",
        ])
        if vat_mode == "drc_20":
            ind_d = q2(totals.get("indicative_drc_vat_gbp", "0.00"), "email_indicative_drc_vat")
            lines.append(DRC_SECTION_55A_TEXT)
            lines.append(f"Indicative 20% Reverse-Charge VAT: £{ind_d:,.2f}")
    elif is_no_remedials:
        lines.extend([
            "Status: NO REMEDIALS REQUIRED (UNPRICED SCHEDULE)",
            "No failed doors requiring remedial pricing were recorded in the supplied survey. No quotation figures have been issued.",
        ])
    else:
        lines.extend([
            "Status: UNPRICED QS REVIEW PACK — QUOTE BLOCKED (HOLD)",
            "No quotation prices have been generated for this pack. Please resolve every item in the Open Hold Register (Tab 3: QS_Unpriced_Actions) and reply to this thread with your written confirmation so we can re-issue a priced schedule.",
        ])
    lines.extend([
        "",
        stage1_boundary_text(building_info.get("jurisdiction")),
        "",
        "Kind regards,",
        _brand_operator_name(),
    ])
    return "\n".join(lines)


def clean_contractor_name(raw_name: str, client_company: str = "") -> str:
    s = safe_plain_text(raw_name, "")
    if not s:
        return "UK Fire Door Remediation Contractor"
    return s


def _safe_decimal(val, default: Decimal | None = Decimal("0.00")) -> Decimal | None:
    if val is None or isinstance(val, float):
        return default
    try:
        return decimal_value(val, "commercial_input")
    except (TypeError, ValueError):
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
        dec = Decimal(str(val))
        if not dec.is_finite():
            return default
        return int(dec.to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _parse_strict_qty(val) -> tuple[int | None, bool]:
    if val is None or isinstance(val, bool):
        return None, True
    try:
        dec = Decimal(str(val))
        if not dec.is_finite() or dec <= 0 or dec != dec.to_integral_value():
            return None, True
        return int(dec), False
    except (InvalidOperation, ValueError, TypeError):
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
            unit_cost_raw = _safe_decimal(m.get("unit_cost_gbp", "0.00"), Decimal("0.00"))
            unit_cost = q2(unit_cost_raw, "material_unit_cost") if unit_cost_raw is not None else None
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
    unit_cost_raw = _safe_decimal(d.get("unit_cost_gbp", "0.00"), Decimal("0.00"))
    unit_cost = q2(unit_cost_raw, "material_unit_cost") if unit_cost_raw is not None else None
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
    set_safe_text_cell(ws_dash["C20"], ", ".join(str(x) for x in passed_ids), "None")
    ws_dash["C20"].font = reg_font
    ws_dash["C20"].border = border
    ws_dash["C20"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws_dash.row_dimensions[20].height = 28

    ws_dash["B21"] = "No Access Door IDs (Re-Booking List)"
    ws_dash["B21"].font = bold_font
    ws_dash["B21"].fill = light_fill
    ws_dash["B21"].border = border
    set_safe_text_cell(ws_dash["C21"], ", ".join(str(x) for x in no_access_ids), "None")
    ws_dash["C21"].font = reg_font
    ws_dash["C21"].border = border
    ws_dash["C21"].alignment = Alignment(horizontal="center", wrap_text=True)
    ws_dash.row_dimensions[21].height = 28

    ws_dash["B22"] = "Quarantined / Excluded Doors (Asbestos / M&E)"
    ws_dash["B22"].font = bold_font
    ws_dash["B22"].fill = p1_fill
    ws_dash["B22"].border = border
    set_safe_text_cell(ws_dash["C22"], excluded_summary, "None")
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
            unit_display = Decimal("0.00")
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
            if c_idx == 12:
                cell = ws_carp.cell(r, c_idx)
                set_safe_text_cell(cell, "Photo evidence not supplied")
                cell.font = reg_font
            elif c_idx in (1, 2, 3, 4, 5, 6, 11, 13):
                cell = ws_carp.cell(r, c_idx)
                set_safe_text_cell(cell, val)
                cell.font = reg_font
            elif c_idx == 8 and isinstance(val, str) and not val.startswith("="):
                cell = ws_carp.cell(r, c_idx)
                set_safe_text_cell(cell, val)
                cell.font = reg_font
            else:
                cell = ws_carp.cell(r, c_idx, val)
                cell.font = reg_font
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if c_idx == 8 and (isinstance(val, (int, float, Decimal)) or str(val).startswith("=")):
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
        c_name = ws_bom.cell(r, 1)
        set_safe_text_cell(c_name, p_name)
        c_name.border = border
        c_name.alignment = Alignment(vertical="center", wrap_text=True)

        c_unit_lbl = ws_bom.cell(r, 2)
        set_safe_text_cell(c_unit_lbl, p_unit)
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

    hourly_raw = _safe_decimal(building_info.get("hourly_rate"), None)
    hourly_rate = q2(hourly_raw, "hourly_rate") if hourly_raw is not None else None
    material_markup = _safe_decimal(building_info.get("material_markup"), None)
    vat_rate = _safe_decimal(building_info.get("vat_rate"), None)
    site_fee_raw = _safe_decimal(building_info.get("site_fee"), Decimal("0.00"))
    site_fee = q2(site_fee_raw, "site_fee") if site_fee_raw is not None else None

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
        c1 = ws_mb.cell(r, 1)
        set_safe_text_cell(c1, d_id)
        c2 = ws_mb.cell(r, 2)
        set_safe_text_cell(c2, m_name)
        c3 = ws_mb.cell(r, 3)
        set_safe_text_cell(c3, m_unit)
        c4 = ws_mb.cell(r, 4, m_qty)
        c5 = ws_mb.cell(r, 5, m_cost)
        # Guarded line total: rejects negative or non-numeric manual entries cleanly
        c6 = ws_mb.cell(r, 6, f"=IF(AND(ISNUMBER(D{r}),ISNUMBER(E{r}),D{r}>0,E{r}>0), ROUND(D{r}*E{r}, 2), 0)")
        c7 = ws_mb.cell(r, 7)
        set_safe_text_cell(c7, row_uid)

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
        # Upright 2-line footer drawn strictly >= 12mm (34pt) above bottom edge; Line 1 above Line 2.
        self.saveState()
        width = self._pagesize[0]
        footer_lines = simpleSplit(stage1_boundary_text(getattr(self, "_jurisdiction", None)), PDF_FONT, 6.2, width - 60)
        self.setFont(PDF_FONT, 6.2)
        self.setFillColor(colors.HexColor("#475569"))
        y = 48 + (len(footer_lines[:4]) - 1) * 8
        for line in footer_lines[:4]:
            self.drawString(20, y, line)
            y -= 8
        self.setFont(PDF_FONT, 7)
        self.setFillColor(colors.HexColor("#64748B"))
        self.drawRightString(width - 20, 36, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def generate_prework_pdf(building_info: dict, doors: list, output_path: str, client_schedule_sha256: str | None = None):
    doc = SimpleDocTemplate(
        output_path,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=82,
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
    total_labour_hrs = q2(Decimal(total_labour_mins) / Decimal("60"), "total_labour_hours")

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
            status = status_labels.get(raw_status, "REVIEW")
            recorded_action = str(record.get("remedial_action") or record.get("required_works") or "").strip()
            action = (recorded_action or "Specification required"
                      if status == "FAIL" else
                      (recorded_action or "Status verification / manual review required" if status == "REVIEW" else
                       ("Safety hold — competent assessment required" if status == "EXCLUDED" and record.get("hazard_hold")
                        else "Outside agreed fire-door scope" if status == "EXCLUDED"
                        else (recorded_action or "No remedial action recorded"))))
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
            net_total = q2(quote_totals["net_total_gbp"], "prework_net_total")
            vat_total = q2(quote_totals["vat_total_gbp"], "prework_vat_total")
            gross_total = q2(quote_totals["gross_total_gbp"], "prework_gross_total")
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
    """White-label Stage 1 upright 2-line footer drawn strictly >= 12mm above bottom edge."""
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
        width = getattr(self, "_pagesize", landscape(A4))[0]
        footer_text = stage1_boundary_text(getattr(self, "_jurisdiction", None))
        footer_lines = simpleSplit(footer_text, PDF_FONT, 6.2, width - 50)
        self.setFont(PDF_FONT, 6.2)
        self.setFillColor(colors.HexColor("#475569"))
        # Line 1 strictly above Line 2; bottom text sits >= 12.7mm (36pt) from bottom edge.
        y = 48 + (len(footer_lines[:4]) - 1) * 8.2
        for line in footer_lines[:4]:
            self.drawString(20, y, line)
            y -= 8.2
        self.setFont(PDF_FONT, 7.2)
        self.setFillColor(colors.HexColor("#334155"))
        self.drawRightString(width - 20, 36, f"Page {self._pageNumber} of {total_pages}")
        self.restoreState()


class _QRBlock(Flowable):
    """Scannable QR code (>= 24.7mm / 70pt) for Job Ref + client schedule SHA-256."""
    def __init__(self, value: str, size: float = 70, label: str = "Verify Job Ref + XLSX SHA-256"):
        super().__init__()
        self.size = size
        self.label = label
        self.width = max(size, 96)
        self.height = size + (12 if label else 0)
        self.widget = QrCodeWidget(value)
        x1, y1, x2, y2 = self.widget.getBounds()
        self.scale_x = size / max(1, x2 - x1)
        self.scale_y = size / max(1, y2 - y1)
        self.drawing = Drawing(x2 - x1, y2 - y1)
        self.drawing.add(self.widget)

    def draw(self):
        self.canv.saveState()
        y_off = 12 if self.label else 0
        self.canv.translate(0, y_off)
        self.canv.scale(self.scale_x, self.scale_y)
        renderPDF.draw(self.drawing, self.canv, 0, 0)
        self.canv.restoreState()
        if self.label:
            self.canv.saveState()
            self.canv.setFont(PDF_FONT, 6.2)
            self.canv.setFillColor(colors.HexColor("#475569"))
            self.canv.drawString(0, 2, self.label)
            self.canv.restoreState()


def _r2(val: Decimal) -> Decimal:
    return q2(val, "generator_money")


def _safe_page_sort_key(raw_page) -> int:
    if isinstance(raw_page, bool) or raw_page is None:
        return 0
    if isinstance(raw_page, int):
        return raw_page if raw_page >= 0 else 0
    m = re.search(r"\d+", str(raw_page))
    return int(m.group(0)) if m else 0


def _strict_nonneg_int(raw, label: str) -> int:
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        raise ValueError(f"Missing required integer field: {label}")
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid integer field {label}: {raw!r}") from exc
    if not dec.is_finite() or dec < 0 or dec != dec.to_integral_value():
        raise ValueError(f"Non-integer or negative field {label}: {raw!r}")
    return int(dec)


def _strict_pos_int(raw, label: str) -> int:
    val = _strict_nonneg_int(raw, label)
    if val <= 0:
        raise ValueError(f"Field {label} must be >= 1: {raw!r}")
    return val


def _strict_nonneg_decimal(raw, label: str) -> Decimal:
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        raise ValueError(f"Missing required numeric field: {label}")
    try:
        dec = decimal_value(raw, label)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid numeric field {label}: {raw!r}") from exc
    if dec < 0:
        raise ValueError(f"Negative or non-finite field {label}: {raw!r}")
    return dec

def _is_invalid_qty(raw) -> bool:
    if raw is None or isinstance(raw, bool):
        return True
    s = str(raw).strip()
    if not s:
        return True
    try:
        dec = Decimal(s)
    except (InvalidOperation, ValueError, TypeError):
        return True
    return (not dec.is_finite()) or dec <= 0 or dec != dec.to_integral_value()


def _safe_source_page_cell(ws_cell, raw_page, *, hold_mode: bool = False) -> None:
    if not isinstance(raw_page, bool) and isinstance(raw_page, int) and raw_page > 0:
        ws_cell.value = raw_page
        return
    if raw_page is None or str(raw_page).strip() == "":
        set_safe_text_cell(ws_cell, "")
        return
    text = _scrub_and_strip_hold(raw_page) if hold_mode else _scrub_only(raw_page)
    if text.isdigit() and int(text) > 0:
        ws_cell.value = int(text)
    else:
        set_safe_text_cell(ws_cell, text)


def _normalise_status_label(rec: dict, failed_ids: set[str] | None = None) -> str:
    labels = {
        "pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS",
        "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED",
    }
    raw = str(rec.get("status") or "").strip().lower()
    if not raw and failed_ids and str(rec.get("door_id")) in failed_ids:
        raw = "fail"
    if raw in labels:
        return labels[raw]
    return "REVIEW"


def _sorted_records(building_info: dict) -> list[dict]:
    records = list(building_info.get("all_status_records") or [])
    if not building_info.get("preserve_record_order"):
        records.sort(key=lambda item: (
            _safe_page_sort_key(item.get("source_page") or item.get("page")),
            natural_door_id_sort_key(item.get("door_id")),
        ))
    return records


def _door_location_text(rec: dict, default: str = "Not supplied") -> str:
    loc = safe_plain_text(rec.get("floor") or rec.get("location"), default)
    try:
        from app.security.pii_scrubber import SENSITIVE_CONTEXT_RE, UNIT_REF_RE
        notes_blob = " ".join(
            str(rec.get(k) or "") for k in ("surveyor_notes", "finding_verbatim", "findings", "defect", "actions_verbatim", "required_works")
        )
        if SENSITIVE_CONTEXT_RE.search(notes_blob):
            loc = UNIT_REF_RE.sub("[REDACTED_UNIT]", loc)
    except Exception:
        return "[REDACTED — SCRUBBER ERROR]"
    return loc


def _door_type_display(rec: dict) -> str:
    dtype = safe_plain_text(rec.get("door_type"), "")
    leaves = rec.get("leaf_count")
    if leaves in (2, "2") and "double" not in dtype.casefold():
        dtype = f"{dtype} (Double Leaf)".strip() if dtype else "Double Leaf"
    elif leaves in (1, "1") and "single" not in dtype.casefold() and not dtype:
        dtype = "Single Leaf"
    return dtype or "Not stated"


def _door_verbatim_finding(rec: dict) -> str:
    if rec.get("finding_verbatim") is not None:
        return safe_plain_text(rec.get("finding_verbatim"), "")
    return safe_plain_text(rec.get("defect") or rec.get("findings") or rec.get("reason"), "")


def _door_verbatim_action(rec: dict, status_label: str) -> str:
    if rec.get("actions_verbatim") is not None:
        return safe_plain_text(rec.get("actions_verbatim"), "")
    if status_label == "FAIL":
        return safe_plain_text(rec.get("remedial_action") or rec.get("required_works"), "Indicative action — specification not supplied")
    if status_label == "EXCLUDED":
        return (
            "Safety hold — do not disturb; refer for competent assessment"
            if rec.get("hazard_hold")
            else "Outside agreed fire-door scope; excluded from remedial pricing"
        )
    return "No remedial action recorded"


def _door_safety_note(rec: dict, status_label: str) -> str:
    raw_notes = safe_plain_text(rec.get("surveyor_notes"), "")
    notes = ""
    if raw_notes:
        try:
            from app.security.pii_scrubber import scrub_text
            notes = safe_plain_text(scrub_text(raw_notes), "")
        except Exception:
            notes = "[NOTE REDACTED — SCRUBBER ERROR]"
    base = {
        "NO ACCESS": "Re-attendance / access required",
        "NOT INSPECTED": "Inspection not undertaken; no defect inferred",
        "EXCLUDED": "Quarantined / excluded from active remedial scope",
    }.get(status_label, "")
    if notes and base and notes.casefold() not in base.casefold():
        return f"{base}; {notes}"
    return notes or base


def _door_spec_status(rec: dict, status_label: str) -> str:
    if rec.get("pass_defect_contradiction") or rec.get("status_contradiction"):
        return "CONTRADICTION — QS review required"
    if status_label == "FAIL" and rec.get("is_unmapped"):
        return "UNMAPPED — spec required"
    if status_label == "FAIL":
        return "MAPPED"
    return ""


def _build_deduped_hold_actions(building_info: dict, records: list[dict]) -> list[list]:
    """Build clean, semantically deduplicated door-level and job-level HOLD action rows."""
    defect_terms = (
        "defective", "damaged", "failed", "faulty", "missing", "disconnected",
        "not latch", "not close", "broken", "cracked", "leak", "unserviceable", "out of tolerance",
    )
    action_rows: list[list] = []
    seen_keys: set[tuple[str, str]] = set()
    door_ids_with_actions: set[str] = set()

    def add_action(door_uid, door_id, status_lbl, rating, reason, source_page="—"):
        reason_text = _scrub_and_strip_hold(reason)
        door_text = _scrub_and_strip_hold(door_id, "Unknown")
        uid_text = _scrub_and_strip_hold(door_uid, door_text)
        rating_text = _scrub_and_strip_hold(rating, "Not supplied")
        page_text = _scrub_and_strip_hold(source_page, "—") if not (not isinstance(source_page, bool) and isinstance(source_page, int) and source_page > 0) else source_page
        norm_reason = re.sub(r"[^a-z0-9]+", " ", reason_text.casefold()).strip()
        key = (door_text.casefold(), norm_reason)
        if not reason_text or key in seen_keys:
            return
        seen_keys.add(key)
        if door_text != "JOB-LEVEL":
            door_ids_with_actions.add(door_text.casefold())
        action_rows.append([uid_text, door_text, status_lbl, rating_text or "Not supplied", reason_text, page_text or "—"])

    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    for rec in records:
        door_id = safe_plain_text(rec.get("door_id"), "Unknown")
        door_uid = safe_plain_text(rec.get("door_uid"), door_id)
        status = _normalise_status_label(rec, failed_ids)
        rating = safe_plain_text(rec.get("rating"), "")
        materials = rec.get("materials") if isinstance(rec.get("materials"), list) else []
        findings = _door_verbatim_finding(rec)
        action = _door_verbatim_action(rec, status)
        orig_status = str(rec.get("original_status") or "").strip().lower()
        low = " ".join([findings, action] + [
            safe_plain_text(m.get("part_needed") or m.get("custom_description"), "")
            for m in materials if isinstance(m, dict)
        ]).casefold()
        door_reasons: list[str] = []

        if rec.get("pass_defect_contradiction") or rec.get("status_contradiction") or (
            (status == "PASS" or orig_status == "pass") and any(t in low for t in defect_terms)
        ):
            door_reasons.append(
                f"Source status recorded as {(orig_status or status).upper()} conflicts with defect/action text — QS to reconcile before release."
            )
        if status == "FAIL" and (rec.get("is_unmapped") or any(isinstance(m, dict) and m.get("is_unmapped") for m in materials)):
            door_reasons.append("Unmapped material/specification — obtain customer-confirmed SKU or written trade specification.")
        if status == "FAIL" and not rating:
            door_reasons.append("Fire rating missing — confirm rating from competent source before remedial specification.")
        if status == "FAIL" and (
            rec.get("quantity_unresolved")
            or rec.get("unquantified_scope")
            or any(isinstance(m, dict) and _is_invalid_qty(m.get("qty")) for m in materials)
        ):
            door_reasons.append("Scope / quantity not quantified — QS to confirm measured quantity and unit.")
        if status == "FAIL" and any(term in low for term in ("bespoke", "doorset replacement", "replace complete doorset", "specialist doorset")):
            door_reasons.append("Bespoke doorset replacement — obtain project-specific competent trade specification and quotation.")
        if status == "EXCLUDED":
            door_reasons.append("Excluded door — QS to confirm the exclusion is within the agreed fire-door scope; no remedial pricing.")
        elif status == "NO ACCESS":
            door_reasons.append("No access — arrange re-attendance/access and complete the required survey.")
        elif status == "NOT INSPECTED":
            door_reasons.append("Not inspected — arrange competent inspection; do not infer condition or remedial scope.")
        elif status == "REVIEW":
            door_reasons.append("Unrecognized or missing survey status — QS to reconcile the record before release.")
        if status == "FAIL" and not door_reasons:
            door_reasons.append("Failed door — QS to confirm remedial scope and customer-approved specification before release.")
        if rec.get("requires_qs_review") and not door_reasons:
            door_reasons.append("Explicit QS review flag — resolve the recorded survey/commercial ambiguity.")
        for reason in door_reasons:
            add_action(door_uid, door_id, status, rating, reason, rec.get("source_page") or rec.get("page"))

    # Collect job-level reasons and semantically deduplicate against door rows and each other.
    job_reasons: list[str] = []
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

    seen_job_norms: list[str] = []
    door_reason_norms = [re.sub(r"[^a-z0-9]+", " ", row[4].casefold()).strip() for row in action_rows]
    for raw_reason in job_reasons:
        cleaned = _scrub_and_strip_hold(raw_reason)
        if not cleaned:
            continue
        norm = re.sub(r"[^a-z0-9]+", " ", cleaned.casefold()).strip()
        if not norm:
            continue
        # Only skip redundant job-level echoes targeting a single door already listed in Tab 3.
        mentioned_doors = [m.group(0).casefold() for m in re.finditer(r"\b[A-Z]{1,4}-\d+[A-Z0-9/-]*\b", cleaned, flags=re.IGNORECASE)]
        if len(mentioned_doors) == 1 and mentioned_doors[0] in door_ids_with_actions and (
            "unmapped" in norm or "fire rating" in norm or "missing" in norm or "contradiction" in norm
            or "malformed" in norm or "quantity" in norm or "pass status" in norm
        ):
            continue
        if any(norm in existing or existing in norm for existing in door_reason_norms):
            continue
        if any(norm == prev or (len(norm) > 25 and (norm in prev or prev in norm)) for prev in seen_job_norms):
            continue
        seen_job_norms.append(norm)
        add_action("JOB-LEVEL", "JOB-LEVEL", "HOLD / REVIEW", "", cleaned, "—")

    return action_rows


def _apply_print_setup(ws, *, landscape_mode: bool = True, title_rows: str | None = "1:1"):
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE if landscape_mode else ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.35
    ws.page_margins.right = 0.35
    ws.page_margins.top = 0.45
    ws.page_margins.bottom = 0.55
    if title_rows:
        ws.print_title_rows = title_rows


def _collect_ready_line_items(building_info: dict, records: list[dict]) -> list[dict]:
    """Flatten READY line items from quote_totals['material_lines'] or failed door materials (fail-closed)."""
    totals = building_info.get("quote_totals") if isinstance(building_info.get("quote_totals"), dict) else {}
    uid_by_id = {safe_plain_text(r.get("door_id"), ""): safe_plain_text(r.get("door_uid") or r.get("door_id"), "") for r in records}
    q_lines = totals.get("material_lines")
    if isinstance(q_lines, list) and q_lines:
        out = []
        total_mins_seen = 0
        for idx, it in enumerate(q_lines):
            if not isinstance(it, dict):
                raise ValueError(f"Malformed quote material line at index {idx}")
            for req_key in ("description", "unit", "pack_rule", "unit_labour_mins"):
                if req_key not in it or it.get(req_key) is None or (isinstance(it.get(req_key), str) and not it.get(req_key).strip()):
                    raise ValueError(f"READY material_lines[{idx}] missing required canonical field '{req_key}'")
            did = _scrub_only(it.get("door_id"), "Unknown")
            uid = _scrub_only(it.get("door_uid") or uid_by_id.get(safe_plain_text(it.get("door_id"), "")) or did, did)
            mat_qty_raw = it.get("mat_billing_qty") if it.get("mat_billing_qty") is not None else it.get("qty")
            lab_qty_raw = it.get("lab_install_qty") if it.get("lab_install_qty") is not None else it.get("qty")
            unit_cost_raw = it.get("unit_material_gbp") if it.get("unit_material_gbp") is not None else it.get("unit_cost_gbp")
            unit_mins_raw = it.get("unit_labour_mins")
            mat_qty = _strict_nonneg_int(mat_qty_raw, f"material_lines[{idx}].mat_billing_qty")
            lab_qty = _strict_nonneg_int(lab_qty_raw, f"material_lines[{idx}].lab_install_qty")
            unit_mat = _r2(_strict_nonneg_decimal(unit_cost_raw, f"material_lines[{idx}].unit_material_gbp"))
            unit_mins = _strict_nonneg_int(unit_mins_raw, f"material_lines[{idx}].unit_labour_mins")
            total_mins_seen += lab_qty * unit_mins
            out.append({
                "door_uid": uid,
                "door_id": did,
                "part_code": _scrub_only(it.get("part_code"), "SKU"),
                "description": _scrub_only(it.get("description") or it.get("part_needed") or it.get("part_code"), "Material item"),
                "unit": _scrub_only(it.get("unit"), "Unit"),
                "billing_rule": _scrub_only(it.get("pack_rule"), "UNIT"),
                "mat_billing_qty": mat_qty,
                "unit_material_gbp": unit_mat,
                "lab_install_qty": lab_qty,
                "unit_labour_mins": unit_mins,
            })
        labour_billed = totals.get("labour_gbp")
        if labour_billed is not None and _strict_nonneg_decimal(labour_billed, "labour_gbp") > 0 and total_mins_seen == 0:
            raise ValueError("READY line items have zero labour minutes while labour_gbp > 0")
        return out
    # Fallback: read from failed door records without inventing quantities or labour defaults.
    out = []
    for rec in records:
        if _normalise_status_label(rec) != "FAIL":
            continue
        did = _scrub_only(rec.get("door_id"), "Unknown")
        uid = _scrub_only(rec.get("door_uid") or rec.get("door_id"), did)
        mats = [m for m in (rec.get("materials") or []) if isinstance(m, dict)]
        raw_door_mins = rec.get("labour_mins") if rec.get("labour_mins") is not None else rec.get("est_time_minutes")
        door_mins = _strict_nonneg_int(raw_door_mins, f"{did}.labour_mins") if raw_door_mins not in (None, "") else 0
        if not mats and door_mins > 0:
            out.append({
                "door_uid": uid, "door_id": did, "part_code": "LABOUR_ONLY",
                "description": "Remedial labour only (no contractor materials)", "unit": "Visit",
                "billing_rule": "LABOUR", "mat_billing_qty": 0, "unit_material_gbp": Decimal("0.00"),
                "lab_install_qty": 1, "unit_labour_mins": door_mins,
            })
            continue
        for idx, m in enumerate(mats):
            qty = _strict_pos_int(m.get("qty"), f"{did}.materials[{idx}].qty")
            mat_qty = _strict_nonneg_int(m.get("mat_billing_qty"), f"{did}.materials[{idx}].mat_billing_qty") if m.get("mat_billing_qty") is not None else qty
            lab_qty = _strict_nonneg_int(m.get("lab_install_qty"), f"{did}.materials[{idx}].lab_install_qty") if m.get("lab_install_qty") is not None else qty
            unit_cost = _r2(_strict_nonneg_decimal(m.get("unit_cost_gbp"), f"{did}.materials[{idx}].unit_cost_gbp"))
            unit_min = _strict_nonneg_int(m.get("unit_labour_mins"), f"{did}.materials[{idx}].unit_labour_mins") if m.get("unit_labour_mins") is not None else 0
            if unit_min == 0 and idx == 0 and door_mins > 0:
                lab_qty = 1
                unit_min = door_mins
            out.append({
                "door_uid": uid, "door_id": did,
                "part_code": _scrub_only(m.get("part_code"), "SKU"),
                "description": _scrub_only(m.get("part_needed") or m.get("custom_description") or m.get("part_code"), "Item"),
                "unit": _scrub_only(m.get("unit"), "Unit"),
                "billing_rule": _scrub_only(m.get("pack_rule"), "UNIT"),
                "mat_billing_qty": mat_qty, "unit_material_gbp": unit_cost,
                "lab_install_qty": lab_qty, "unit_labour_mins": unit_min,
            })
    return out


def _write_ready_three_tab_workbook(building_info: dict, records: list[dict], output_path: str):
    """Exact 3-tab fdest_verify.py READY workbook with restricted AST formulas & cached <v> XML."""
    wb = openpyxl.Workbook()
    wb.calculation.calcMode = "auto"
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.forceFullCalc = True
    ws_cs = wb.active
    ws_cs.title = "Commercial_Summary"
    ws_sched = wb.create_sheet("Client_Tender_Schedule")
    ws_li = wb.create_sheet("Remedial_Line_Items")

    navy_fill = PatternFill("solid", fgColor="1B365D")
    blue_fill = PatternFill("solid", fgColor="2C5282")
    light_fill = PatternFill("solid", fgColor="F1F5F9")
    white_bold = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=14, bold=True, color="1B365D")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    body_font = Font(name="Calibri", size=10, color="1F2937")
    side = Side(style="thin", color="CBD5E0")
    border = Border(left=side, right=side, top=side, bottom=side)

    totals = building_info.get("quote_totals") or {}
    hourly_raw = totals.get("hourly_rate_gbp") if totals.get("hourly_rate_gbp") is not None else building_info.get("hourly_rate")
    hourly = _strict_nonneg_decimal(hourly_raw, "hourly_rate")
    if totals.get("material_markup_pct") is not None:
        markup_pct = _strict_nonneg_decimal(totals.get("material_markup_pct"), "material_markup_pct")
    elif building_info.get("material_markup_pct") is not None:
        markup_pct = _strict_nonneg_decimal(building_info.get("material_markup_pct"), "material_markup_pct")
    elif building_info.get("material_markup") is not None:
        markup_pct = _strict_nonneg_decimal(building_info.get("material_markup"), "material_markup") * Decimal("100")
    else:
        raise ValueError("Missing approved material_markup for READY workbook")
    raw_sf = building_info.get("site_fee") if building_info.get("site_fee") is not None else building_info.get("setup_fee_gbp", totals.get("site_fee_gbp"))
    if raw_sf is None or (isinstance(raw_sf, str) and not raw_sf.strip()):
        raise ValueError("Missing approved site_fee for READY workbook")
    if str(raw_sf).strip().upper() in {"CONFIRMED_ZERO", "NOT_APPLICABLE", "NONE"}:
        site_fee = Decimal("0.00")
    else:
        site_fee = _r2(_strict_nonneg_decimal(raw_sf, "site_fee"))
    raw_vat_treatment = totals.get("vat_treatment") or building_info.get("vat_treatment")
    if raw_vat_treatment is None or not str(raw_vat_treatment).strip():
        raise ValueError("Missing explicit vat_treatment for READY workbook")
    vat_treatment = str(raw_vat_treatment).strip().lower()
    if vat_treatment == "exempt":
        raise ValueError("VAT-exempt treatment cannot be released without explicit confirmation")
    if vat_treatment in {"drc_20", "not_vat_registered"}:
        vat_rate_in = Decimal("0.00")
    else:
        vat_raw = building_info.get("vat_rate") if building_info.get("vat_rate") is not None else totals.get("vat_rate")
        vat_rate_in = _strict_nonneg_decimal(vat_raw, "vat_rate") if vat_raw is not None else Decimal("0.20")

    line_items = _collect_ready_line_items(building_info, records)
    last_d = max(2, len(records) + 1)
    last_li = max(2, len(line_items) + 1)

    # Precompute exact Decimal ledger values for cached XML <v> tags.
    door_mat: dict[str, Decimal] = {}
    door_mins: dict[str, Decimal] = {}
    cached_li: dict[str, str] = {}
    mat_base = Decimal("0.00")
    total_mins = Decimal("0")
    for idx, it in enumerate(line_items, start=2):
        l_mat = _r2(Decimal(it["mat_billing_qty"]) * it["unit_material_gbp"])
        l_min = Decimal(it["lab_install_qty"]) * Decimal(it["unit_labour_mins"])
        mat_base += l_mat
        total_mins += l_min
        uid = it["door_uid"]
        door_mat[uid] = door_mat.get(uid, Decimal("0.00")) + l_mat
        door_mins[uid] = door_mins.get(uid, Decimal("0")) + l_min
        cached_li[f"I{idx}"] = str(l_mat)
        cached_li[f"L{idx}"] = str(l_min)
    mat_base = _r2(mat_base)
    mat_markup = _r2((mat_base * markup_pct) / Decimal("100"))
    mat_inc = _r2(mat_base + mat_markup)
    labour_total = _r2((total_mins * hourly) / Decimal("60"))
    net_total = _r2(mat_inc + labour_total + site_fee)
    vat_charged = _r2(net_total * vat_rate_in)
    total_payable = _r2(net_total + vat_charged)
    indicative_drc = _r2(net_total * Decimal("0.20")) if vat_treatment == "drc_20" else Decimal("0.00")

    if totals.get("status") == "REQUOTE_READY":
        expected_net = _r2(_strict_nonneg_decimal(totals.get("net_total_gbp"), "quote_totals.net_total_gbp"))
        expected_vat = _r2(_strict_nonneg_decimal(totals.get("vat_total_gbp"), "quote_totals.vat_total_gbp"))
        expected_gross = _r2(_strict_nonneg_decimal(totals.get("gross_total_gbp"), "quote_totals.gross_total_gbp"))
        if (net_total, vat_charged, total_payable) != (expected_net, expected_vat, expected_gross):
            raise ValueError(
                f"READY workbook ledger mismatch: excel=({net_total}, {vat_charged}, {total_payable}) "
                f"!= quote_totals=({expected_net}, {expected_vat}, {expected_gross})"
            )

    # Tab 2: Client_Tender_Schedule (Row 1 headers, data Row 2+, Col A=door_uid, Col F=status, Col H=finding, Col I=action, Col N/O=SUMIF)
    sched_headers = [
        "Door_UID", "Door ID", "Full Location (Floor + Room)", "Door Type", "Fire Rating",
        "Status", "Original Status", "Recorded finding / observation",
        "Indicative remedial action (for QS review)", "Line item / specification status",
        "Priority", "Source Page", "Safety / Access Note",
        "Door Material (£)", "Door Labour (Mins)",
    ]
    for c_idx, h in enumerate(sched_headers, start=1):
        cell = ws_sched.cell(1, c_idx, h)
        cell.font = white_bold
        cell.fill = blue_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    status_counts = {k: 0 for k in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED")}
    cached_sched: dict[str, str] = {}
    for r_idx, rec in enumerate(records, start=2):
        did = _scrub_only(rec.get("door_id"), "Unknown")
        uid = _scrub_only(rec.get("door_uid") or rec.get("door_id"), did)
        status_lbl = _normalise_status_label(rec, failed_ids)
        if status_lbl in status_counts:
            status_counts[status_lbl] += 1
        orig_raw = str(rec.get("original_status") or "").strip().lower()
        orig_lbl = {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS", "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}.get(orig_raw, status_lbl)
        set_safe_text_cell(ws_sched.cell(r_idx, 1), uid)
        set_safe_text_cell(ws_sched.cell(r_idx, 2), did)
        set_safe_text_cell(ws_sched.cell(r_idx, 3), _scrub_only(_door_location_text(rec), "Not supplied"))
        set_safe_text_cell(ws_sched.cell(r_idx, 4), _scrub_only(_door_type_display(rec)))
        set_safe_text_cell(ws_sched.cell(r_idx, 5), _scrub_only(rec.get("rating"), "Not supplied"))
        set_safe_text_cell(ws_sched.cell(r_idx, 6), status_lbl)
        set_safe_text_cell(ws_sched.cell(r_idx, 7), orig_lbl)
        set_safe_text_cell(ws_sched.cell(r_idx, 8), _scrub_only(_door_verbatim_finding(rec)))
        set_safe_text_cell(ws_sched.cell(r_idx, 9), _scrub_only(_door_verbatim_action(rec, status_lbl)))
        set_safe_text_cell(ws_sched.cell(r_idx, 10), _scrub_only(_door_spec_status(rec, status_lbl)))
        set_safe_text_cell(ws_sched.cell(r_idx, 11), _scrub_only(rec.get("priority") or rec.get("priority_text"), "Not stated"))
        _safe_source_page_cell(ws_sched.cell(r_idx, 12), rec.get("source_page") or rec.get("page"), hold_mode=False)
        set_safe_text_cell(ws_sched.cell(r_idx, 13), _scrub_only(_door_safety_note(rec, status_lbl)))
        if line_items:
            ws_sched.cell(r_idx, 14, f"=SUMIF(Remedial_Line_Items!$A$2:$A${last_li},A{r_idx},Remedial_Line_Items!$I$2:$I${last_li})")
            ws_sched.cell(r_idx, 15, f"=SUMIF(Remedial_Line_Items!$A$2:$A${last_li},A{r_idx},Remedial_Line_Items!$L$2:$L${last_li})")
        else:
            ws_sched.cell(r_idx, 14, "=ROUND(0,2)")
            ws_sched.cell(r_idx, 15, "=ROUND(0,0)")
        ws_sched.cell(r_idx, 14).number_format = GBP_FMT
        ws_sched.cell(r_idx, 15).number_format = "0"
        cached_sched[f"N{r_idx}"] = str(_r2(door_mat.get(uid, Decimal("0.00"))))
        cached_sched[f"O{r_idx}"] = str(door_mins.get(uid, Decimal("0")))
        for c_idx in range(1, 16):
            cell = ws_sched.cell(r_idx, c_idx)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    for idx, width in enumerate([13, 12, 26, 18, 12, 15, 14, 38, 40, 22, 14, 10, 28, 16, 15], start=1):
        ws_sched.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    ws_sched.freeze_panes = "C2"
    ws_sched.auto_filter.ref = f"A1:O{last_d}"
    _apply_print_setup(ws_sched, landscape_mode=True, title_rows="1:1")

    # Tab 3: Remedial_Line_Items (Row 1 headers, data Row 2+)
    li_headers = [
        "Door_UID", "Door ID", "Part Code / SKU", "Description", "Unit", "Billing Rule",
        "Mat Billing Qty", "Unit Material (£)", "Line Material (£)",
        "Lab Install Qty", "Unit Labour (Mins)", "Line Labour (Mins)",
    ]
    for c_idx, h in enumerate(li_headers, start=1):
        cell = ws_li.cell(1, c_idx, h)
        cell.font = white_bold
        cell.fill = blue_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    for r_idx, it in enumerate(line_items, start=2):
        set_safe_text_cell(ws_li.cell(r_idx, 1), it["door_uid"])
        set_safe_text_cell(ws_li.cell(r_idx, 2), it["door_id"])
        set_safe_text_cell(ws_li.cell(r_idx, 3), it["part_code"])
        set_safe_text_cell(ws_li.cell(r_idx, 4), it["description"])
        set_safe_text_cell(ws_li.cell(r_idx, 5), it["unit"])
        set_safe_text_cell(ws_li.cell(r_idx, 6), it["billing_rule"])
        ws_li.cell(r_idx, 7, it["mat_billing_qty"]).number_format = "0"
        ws_li.cell(r_idx, 8, it["unit_material_gbp"]).number_format = GBP_FMT
        ws_li.cell(r_idx, 9, f"=ROUND(G{r_idx}*H{r_idx},2)").number_format = GBP_FMT
        ws_li.cell(r_idx, 10, it["lab_install_qty"]).number_format = "0"
        ws_li.cell(r_idx, 11, it["unit_labour_mins"]).number_format = "0"
        ws_li.cell(r_idx, 12, f"=J{r_idx}*K{r_idx}").number_format = "0"
        for c_idx in range(1, 13):
            cell = ws_li.cell(r_idx, c_idx)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    for idx, width in enumerate([13, 12, 20, 40, 10, 12, 14, 15, 16, 14, 16, 15], start=1):
        ws_li.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    ws_li.freeze_panes = "A2"
    _apply_print_setup(ws_li, landscape_mode=True, title_rows="1:1")

    # Tab 1: Commercial_Summary (immutable fdest_verify.py B14:B35 contract)
    ws_cs.sheet_view.showGridLines = False
    ws_cs.merge_cells("A1:C1")
    ws_cs["A1"] = "COMMERCIAL SUMMARY — STAGE 1 DESKTOP ESTIMATE (FOR QS REVIEW)"
    ws_cs["A1"].font = title_font
    ws_cs["A1"].fill = light_fill
    ws_cs.row_dimensions[1].height = 24
    meta_rows = [
        (2, "Job Reference", _scrub_only(building_info.get("job_id"), "Not supplied")),
        (3, "Client / End-User", _scrub_only(building_info.get("client_company"), "Not supplied")),
        (4, "Contractor", _scrub_only(building_info.get("contractor_company"), "Not supplied")),
        (5, "Site / Postcode", _scrub_only(building_info.get("building_name"), "Not supplied")),
        (6, "Survey Date", _scrub_only(building_info.get("survey_date"), "Not stated")),
        (7, "Estimate Date", _scrub_only(building_info.get("estimate_date"), datetime.now(timezone.utc).strftime("%d %b %Y"))),
        (8, "Survey Standard", _scrub_only(building_info.get("survey_standard"), "Not stated")),
        (9, "Estimate Reference", _scrub_only(building_info.get("estimate_reference_standard") or building_info.get("standard_version"), "BS 8214:2026")),
        (10, "Jurisdiction", _scrub_only(building_info.get("jurisdiction"), "England & Wales")),
        (11, "VAT Treatment", vat_treatment.upper()),
        (12, "Release State", "READY"),
    ]
    for r_idx, lbl, val in meta_rows:
        ws_cs.cell(r_idx, 1, lbl).font = bold_font
        set_safe_text_cell(ws_cs.cell(r_idx, 2), val)
        ws_cs.cell(r_idx, 2).alignment = Alignment(wrap_text=True, vertical="top")
    for c_idx, h in enumerate(["Schedule Metric / Commercial Line", "Value", "Notes"], start=1):
        cell = ws_cs.cell(13, c_idx, h)
        cell.font = white_bold
        cell.fill = navy_fill
        cell.border = border

    ws_cs["A14"], ws_cs["B14"], ws_cs["C14"] = "PASS", f'=COUNTIF(Client_Tender_Schedule!$F$2:$F${last_d},"PASS")', "No remedial scope listed"
    ws_cs["A15"], ws_cs["B15"], ws_cs["C15"] = "FAIL", f'=COUNTIF(Client_Tender_Schedule!$F$2:$F${last_d},"FAIL")', "Active remedial scope"
    ws_cs["A16"], ws_cs["B16"], ws_cs["C16"] = "NO ACCESS", f'=COUNTIF(Client_Tender_Schedule!$F$2:$F${last_d},"NO ACCESS")', "Re-attendance required"
    ws_cs["A17"], ws_cs["B17"], ws_cs["C17"] = "NOT INSPECTED", f'=COUNTIF(Client_Tender_Schedule!$F$2:$F${last_d},"NOT INSPECTED")', "No defect inferred"
    ws_cs["A18"], ws_cs["B18"], ws_cs["C18"] = "EXCLUDED", f'=COUNTIF(Client_Tender_Schedule!$F$2:$F${last_d},"EXCLUDED")', "Out of active scope / hazard hold"
    ws_cs["A19"], ws_cs["B19"], ws_cs["C19"] = "TOTAL SURVEYED DOORS", "=SUM(B14:B18)", "Sum of 5 status buckets"
    ws_cs["A20"] = "Approved Contractor Inputs (Editable)"
    ws_cs["A20"].font = white_bold
    ws_cs["A20"].fill = blue_fill
    ws_cs["A21"], ws_cs["B21"], ws_cs["C21"] = "Hourly Labour Rate (£/hr)", hourly, "Confirmed contractor rate"
    ws_cs["A22"], ws_cs["B22"], ws_cs["C22"] = "Material Markup (%)", markup_pct, "Percentage (e.g. 12.5 = 12.5%)"
    ws_cs["A23"], ws_cs["B23"], ws_cs["C23"] = "Site / Setup Fee (£)", site_fee, "0.00 = CONFIRMED_ZERO"
    ws_cs["A24"], ws_cs["B24"], ws_cs["C24"] = "VAT Rate Charged (ratio)", vat_rate_in, "0.20 standard; 0.00 DRC / non-VAT"
    ws_cs["A25"] = "Decimal Formula Ledger (ROUND_HALF_UP)"
    ws_cs["A25"].font = white_bold
    ws_cs["A25"].fill = blue_fill
    ws_cs["A26"], ws_cs["B26"], ws_cs["C26"] = "Material Base (£)", f"=SUM(Remedial_Line_Items!$I$2:$I${last_li})" if line_items else "=ROUND(0,2)", "Sum of Remedial_Line_Items col I"
    ws_cs["A27"], ws_cs["B27"], ws_cs["C27"] = "Material Markup (£)", "=ROUND((B26*B22)/100,2)", "Applied on material base"
    ws_cs["A28"], ws_cs["B28"], ws_cs["C28"] = "Materials Inc. Markup (£)", "=ROUND(B26+B27,2)", "Base + markup"
    ws_cs["A29"], ws_cs["B29"], ws_cs["C29"] = "Total Labour Minutes", f"=SUM(Remedial_Line_Items!$L$2:$L${last_li})" if line_items else "=ROUND(0,0)", "Sum of Remedial_Line_Items col L"
    ws_cs["A30"], ws_cs["B30"], ws_cs["C30"] = "Labour Total (£)", "=ROUND((B29*B21)/60,2)", "Minutes × hourly rate ÷ 60"
    ws_cs["A31"], ws_cs["B31"], ws_cs["C31"] = "Site / Setup Fee (£)", "=ROUND(B23,2)", "Fixed site charge"
    ws_cs["A32"], ws_cs["B32"], ws_cs["C32"] = "Net Total (£)", "=ROUND(B28+B30+B31,2)", "Excl. VAT"
    ws_cs["A33"], ws_cs["B33"], ws_cs["C33"] = "VAT Charged (£)", "=ROUND(B32*B24,2)", "0.00 when DRC s.55A or non-VAT"
    ws_cs["A34"], ws_cs["B34"], ws_cs["C34"] = "Total Payable (£)", "=ROUND(B32+B33,2)", "Net + VAT charged"
    ws_cs["A35"], ws_cs["B35"], ws_cs["C35"] = (
        "Indicative 20% DRC VAT (£)",
        "=ROUND(B32*0.20,2)" if vat_treatment == "drc_20" else "=ROUND(0,2)",
        "HMRC s.55A customer self-accounted" if vat_treatment == "drc_20" else "Not applicable",
    )

    for r in (21, 23, 26, 27, 28, 30, 31, 32, 33, 34, 35):
        ws_cs[f"B{r}"].number_format = GBP_FMT
    ws_cs["B22"].number_format = "0.000"
    ws_cs["B24"].number_format = "0.00"
    for r in (14, 15, 16, 17, 18, 19, 29):
        ws_cs[f"B{r}"].number_format = "0"
    for r in range(14, 36):
        for c_idx in range(1, 4):
            cell = ws_cs.cell(r, c_idx)
            cell.border = border
            if r not in (20, 25):
                cell.font = bold_font if r in (19, 32, 34) else body_font
            cell.alignment = Alignment(vertical="center", wrap_text=True)

    note_row = 37
    if vat_treatment == "drc_20":
        ws_cs.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=3)
        ws_cs.cell(note_row, 1, DRC_SECTION_55A_TEXT).font = bold_font
        ws_cs.cell(note_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
        ws_cs.row_dimensions[note_row].height = 30
        note_row += 1
    elif vat_treatment == "standard" and building_info.get("cis_mentioned"):
        ws_cs.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=3)
        ws_cs.cell(
            note_row, 1,
            "CIS Note: Construction Industry Scheme (CIS) was referenced; confirm whether HMRC Domestic Reverse Charge s.55A applies before invoicing. Standard 20% VAT applied pending confirmation.",
        ).font = bold_font
        ws_cs.cell(note_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
        ws_cs.row_dimensions[note_row].height = 30
        note_row += 1
    ws_cs.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=3)
    ws_cs.cell(note_row, 1, stage1_boundary_text(building_info.get("jurisdiction"))).font = Font(name="Calibri", size=9, italic=True, color="475569")
    ws_cs.cell(note_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    ws_cs.row_dimensions[note_row].height = 34
    note_row += 2
    ws_cs.cell(note_row, 1, "QS Written Sign-Off").font = bold_font
    ws_cs.cell(note_row + 1, 1, "Qualified QS Name / Reg:")
    ws_cs.cell(note_row + 2, 1, "Signature / Date:")

    ws_cs.column_dimensions["A"].width = 36
    ws_cs.column_dimensions["B"].width = 24
    ws_cs.column_dimensions["C"].width = 42
    _apply_print_setup(ws_cs, landscape_mode=True, title_rows=None)

    cached_cs = {
        "B14": str(status_counts["PASS"]),
        "B15": str(status_counts["FAIL"]),
        "B16": str(status_counts["NO ACCESS"]),
        "B17": str(status_counts["NOT INSPECTED"]),
        "B18": str(status_counts["EXCLUDED"]),
        "B19": str(sum(status_counts.values())),
        "B26": str(mat_base),
        "B27": str(mat_markup),
        "B28": str(mat_inc),
        "B29": str(total_mins),
        "B30": str(labour_total),
        "B31": str(site_fee),
        "B32": str(net_total),
        "B33": str(vat_charged),
        "B34": str(total_payable),
        "B35": str(indicative_drc),
    }

    wb.properties.title = "Client Tender Schedule — Stage 1 Desktop Estimate (READY)"
    wb.properties.creator = _brand_operator_name()
    wb.properties.subject = "Three-tab fdest_verify-compliant READY tender schedule"
    wb.save(output_path)
    _inject_cached_formula_values(output_path, {
        "Commercial_Summary": cached_cs,
        "Client_Tender_Schedule": cached_sched,
        "Remedial_Line_Items": cached_li,
    })


def generate_client_tender_schedule(building_info: dict, output_path: str):
    """Build exact 3-tab fdest_verify.py workbook (READY formula ledger or static HOLD/NO_REMEDIALS)."""
    records = _sorted_records(building_info)
    raw_state = str(building_info.get("release_state") or "HOLD").upper()
    is_ready = _is_ready_deliverable(building_info)
    if is_ready:
        _write_ready_three_tab_workbook(building_info, records, output_path)
        return
    state = "NO_REMEDIALS_REQUIRED" if raw_state == "NO_REMEDIALS_REQUIRED" else ("HOLD" if raw_state == "READY" else raw_state)

    wb = openpyxl.Workbook()
    summary = wb.active
    summary.title = "QS_Review_Summary"
    schedule = wb.create_sheet("Client_Tender_Schedule")
    actions = wb.create_sheet("QS_Unpriced_Actions")
    title_font = Font(name="Calibri", size=14, bold=True, color="1B365D")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="1F2937")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    warn_font = Font(name="Calibri", size=10, bold=True, color="991B1B")
    side = Side(style="thin", color="CBD5E0")
    border = Border(left=side, right=side, top=side, bottom=side)

    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    counts = {k: 0 for k in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED")}
    for rec in records:
        lbl = _normalise_status_label(rec, failed_ids)
        if lbl in counts:
            counts[lbl] += 1

    action_rows = _build_deduped_hold_actions(building_info, records)

    # Tab 1: QS_Review_Summary (zero £, zero formulas, sheet-protected)
    summary.sheet_view.showGridLines = False
    summary.merge_cells("A1:D1")
    if building_info.get("is_trial"):
        summary["A1"] = "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION"
        summary["A1"].fill = PatternFill("solid", fgColor="B91C1C")
        summary["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    elif state == "NO_REMEDIALS_REQUIRED":
        summary["A1"] = "QS REVIEW SUMMARY — NO REMEDIALS REQUIRED (UNPRICED)"
        summary["A1"].fill = PatternFill("solid", fgColor="166534")
        summary["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    else:
        summary["A1"] = "QS REVIEW SUMMARY — UNPRICED QS REVIEW PACK (QUOTE BLOCKED / HOLD)"
        summary["A1"].fill = PatternFill("solid", fgColor="991B1B")
        summary["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    summary["A1"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    summary.row_dimensions[1].height = 28

    meta = [
        ("Job Reference", building_info.get("job_id") or "Not supplied"),
        ("Client / End-User", building_info.get("client_company") or "Not supplied"),
        ("Contractor", building_info.get("contractor_company") or "Not supplied"),
        ("Site & Postcode", building_info.get("building_name") or "Not supplied"),
        ("Survey Date", building_info.get("survey_date") or "Not stated"),
        ("Estimate / Run Date", building_info.get("estimate_date") or datetime.now(timezone.utc).strftime("%d %b %Y")),
        ("Survey Standard", building_info.get("survey_standard") or "Not stated"),
        ("Estimate Reference", building_info.get("estimate_reference_standard") or building_info.get("standard_version") or "BS 8214:2026"),
        ("Jurisdiction", building_info.get("jurisdiction") or "England & Wales"),
        ("Release State", state),
    ]
    for lbl, val in meta:
        r = summary.max_row + 1
        summary.cell(r, 1, lbl).font = bold_font
        set_safe_text_cell(summary.cell(r, 2), _scrub_and_strip_hold(val))
        summary.cell(r, 1).border = border
        summary.cell(r, 2).border = border
        summary.cell(r, 2).alignment = Alignment(wrap_text=True, vertical="top")

    hdr_r = summary.max_row + 2
    summary.cell(hdr_r, 1, "Door Status Counts").font = header_font
    summary.cell(hdr_r, 1).fill = PatternFill("solid", fgColor="2C5282")
    summary.cell(hdr_r, 2, "Count").font = header_font
    summary.cell(hdr_r, 2).fill = PatternFill("solid", fgColor="2C5282")
    for lbl in ("Total Surveyed", "PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED"):
        r = summary.max_row + 1
        summary.cell(r, 1, lbl).font = bold_font if lbl == "Total Surveyed" else body_font
        summary.cell(r, 2, len(records) if lbl == "Total Surveyed" else counts[lbl]).font = bold_font if lbl == "Total Surveyed" else body_font
        summary.cell(r, 1).border = border
        summary.cell(r, 2).border = border

    rh = summary.max_row + 2
    summary.merge_cells(start_row=rh, start_column=1, end_row=rh, end_column=4)
    summary.cell(rh, 1, "Open Hold Register / Unresolved Review Reasons (See Tab 3: QS_Unpriced_Actions)").font = header_font
    summary.cell(rh, 1).fill = PatternFill("solid", fgColor="2C5282")
    if action_rows:
        for row in action_rows[:40]:
            r = summary.max_row + 1
            set_safe_text_cell(summary.cell(r, 1), _scrub_and_strip_hold(row[1]))
            summary.cell(r, 1).font = bold_font
            summary.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
            set_safe_text_cell(summary.cell(r, 2), _scrub_and_strip_hold(row[4]))
            summary.cell(r, 1).border = border
            summary.cell(r, 2).border = border
            summary.cell(r, 2).alignment = Alignment(wrap_text=True, vertical="top")
        if len(action_rows) > 40:
            r = summary.max_row + 1
            set_safe_text_cell(summary.cell(r, 1), "OVERFLOW")
            summary.cell(r, 1).font = bold_font
            summary.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
            set_safe_text_cell(
                summary.cell(r, 2),
                f"... +{len(action_rows) - 40} more open hold(s) — see Tab 3 QS_Unpriced_Actions",
            )
            summary.cell(r, 1).border = border
            summary.cell(r, 2).border = border
            summary.cell(r, 2).alignment = Alignment(wrap_text=True, vertical="top")
    else:
        r = summary.max_row + 1
        summary.cell(r, 1, "CLEAR").font = bold_font
        summary.cell(r, 2, "No open holds or unpriced actions.").font = body_font

    br = summary.max_row + 2
    summary.merge_cells(start_row=br, start_column=1, end_row=br, end_column=4)
    summary.cell(br, 1, stage1_boundary_text(building_info.get("jurisdiction"))).font = Font(name="Calibri", size=9, italic=True, color="475569")
    summary.cell(br, 1).alignment = Alignment(wrap_text=True, vertical="top")
    summary.row_dimensions[br].height = 36

    sr = summary.max_row + 2
    summary.cell(sr, 1, "QS Written Sign-Off").font = bold_font
    summary.cell(sr + 1, 1, "Estimator / QS Name & Reg:")
    summary.cell(sr + 2, 1, "Signature / Date:")
    for col, width in {"A": 30, "B": 56, "C": 16, "D": 16}.items():
        summary.column_dimensions[col].width = width
    summary.freeze_panes = "A2"
    summary.protection.sheet = True
    _apply_print_setup(summary, landscape_mode=True, title_rows=None)

    # Tab 2: Client_Tender_Schedule (Row 1 headers, data Row 2+, EXACTLY 13 columns A..M)
    sched_headers = [
        "Door_UID", "Door ID", "Full Location (Floor + Room)", "Door Type", "Fire Rating",
        "Status", "Original Status", "Recorded finding / observation",
        "Indicative remedial action (for QS review)", "Line item / specification status",
        "Priority", "Source Page", "Safety / Access Note",
    ]
    for c_idx, h in enumerate(sched_headers, start=1):
        cell = schedule.cell(1, c_idx, h)
        cell.font = header_font
        cell.fill = PatternFill("solid", fgColor="2C5282")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    for r_idx, rec in enumerate(records, start=2):
        did = _scrub_and_strip_hold(rec.get("door_id"), "Unknown")
        uid = _scrub_and_strip_hold(rec.get("door_uid") or rec.get("door_id"), did)
        status_lbl = _normalise_status_label(rec, failed_ids)
        orig_raw = str(rec.get("original_status") or "").strip().lower()
        orig_lbl = {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS", "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}.get(orig_raw, status_lbl)
        set_safe_text_cell(schedule.cell(r_idx, 1), uid)
        set_safe_text_cell(schedule.cell(r_idx, 2), did)
        set_safe_text_cell(schedule.cell(r_idx, 3), _scrub_and_strip_hold(_door_location_text(rec), "Not supplied"))
        set_safe_text_cell(schedule.cell(r_idx, 4), _scrub_and_strip_hold(_door_type_display(rec)))
        set_safe_text_cell(schedule.cell(r_idx, 5), _scrub_and_strip_hold(rec.get("rating"), "Not supplied"))
        set_safe_text_cell(schedule.cell(r_idx, 6), status_lbl)
        set_safe_text_cell(schedule.cell(r_idx, 7), orig_lbl)
        set_safe_text_cell(schedule.cell(r_idx, 8), _scrub_and_strip_hold(_door_verbatim_finding(rec)))
        set_safe_text_cell(schedule.cell(r_idx, 9), _scrub_and_strip_hold(_door_verbatim_action(rec, status_lbl)))
        set_safe_text_cell(schedule.cell(r_idx, 10), _scrub_and_strip_hold(_door_spec_status(rec, status_lbl)))
        set_safe_text_cell(schedule.cell(r_idx, 11), _scrub_and_strip_hold(rec.get("priority") or rec.get("priority_text"), "Not stated"))
        _safe_source_page_cell(schedule.cell(r_idx, 12), rec.get("source_page") or rec.get("page"), hold_mode=True)
        set_safe_text_cell(schedule.cell(r_idx, 13), _scrub_and_strip_hold(_door_safety_note(rec, status_lbl)))
        for c_idx in range(1, 14):
            cell = schedule.cell(r_idx, c_idx)
            cell.font = body_font
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border

    for idx, width in enumerate([13, 12, 27, 18, 13, 15, 14, 40, 42, 24, 14, 10, 32], 1):
        schedule.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    schedule.freeze_panes = "C2"
    schedule.auto_filter.ref = f"A1:M{max(1, len(records) + 1)}"
    schedule.protection.sheet = True
    _apply_print_setup(schedule, landscape_mode=True, title_rows="1:1")

    # Tab 3: QS_Unpriced_Actions (deduplicated door-level + clean job-level holds)
    actions.sheet_view.showGridLines = False
    for c_idx, h in enumerate(["Door_UID", "Door ID", "Status", "Fire Rating", "Unresolved item / QS action", "Source Page"], start=1):
        cell = actions.cell(1, c_idx, h)
        cell.font = header_font
        cell.fill = PatternFill("solid", fgColor="2C5282")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    if not action_rows:
        action_rows = [["—", "—", "CLEAR", "—", "No unpriced remedial actions required", "—"]]
    for r_idx, row in enumerate(action_rows, start=2):
        for c_idx, value in enumerate(row, start=1):
            cell = actions.cell(r_idx, c_idx)
            if c_idx == 6 and not isinstance(value, bool) and isinstance(value, int) and value > 0:
                cell.value = value
            else:
                set_safe_text_cell(cell, _scrub_and_strip_hold(value))
            cell.font = warn_font if c_idx == 5 and row[2] not in ("CLEAR",) else body_font
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
    for col, width in {"A": 13, "B": 13, "C": 15, "D": 15, "E": 86, "F": 12}.items():
        actions.column_dimensions[col].width = width
    actions.freeze_panes = "A2"
    actions.protection.sheet = True
    _apply_print_setup(actions, landscape_mode=True, title_rows="1:1")

    # Final defensive sweep: zero £ / GBP / pricing summary labels in HOLD workbook
    # without mutating data_type='s' / quotePrefix back to live formulas.
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and (
                    "£" in cell.value
                    or _HOLD_FORBIDDEN_PHRASES_RE.search(cell.value)
                    or re.search(r"(?i)\bGBP\b", cell.value)
                ):
                    set_safe_text_cell(cell, _strip_hold_currency(cell.value))
    wb.properties.title = "Static HOLD — QS Review Summary, Client Tender Schedule and Unpriced Actions"
    wb.properties.creator = _brand_operator_name()
    wb.properties.subject = "Three-tab non-priced HOLD workbook; contractor QS review required"
    wb.save(output_path)


def _status_pill_color(status_lbl: str) -> tuple[str, str]:
    return {
        "PASS": ("#DCFCE7", "#166534"),
        "FAIL": ("#FEE2E2", "#991B1B"),
        "NO ACCESS": ("#FEF3C7", "#92400E"),
        "NOT INSPECTED": ("#E0E7FF", "#3730A3"),
        "EXCLUDED": ("#F1F5F9", "#475569"),
    }.get(status_lbl, ("#FEF3C7", "#92400E"))


def generate_client_tender_pack_pdf(building_info: dict, output_path: str):
    """Build paid-level landscape A4 PDF (DejaVuSans Unicode, >=12mm footer, HOLD banner / READY summary)."""
    records = _sorted_records(building_info)
    failed_ids = {str(x.get("door_id")) for x in records if x.get("remedial_action")}
    raw_state = str(building_info.get("release_state") or "HOLD").upper()
    totals = building_info.get("quote_totals") if isinstance(building_info.get("quote_totals"), dict) else None
    is_ready = _is_ready_deliverable(building_info)
    is_no_remedials = (raw_state == "NO_REMEDIALS_REQUIRED") and not is_ready
    _clean_txt = _scrub_only if is_ready else _scrub_and_strip_hold

    counts = {k: 0 for k in ("PASS", "FAIL", "NO ACCESS", "NOT INSPECTED", "EXCLUDED")}
    rows = []
    for rec in records:
        did = _clean_txt(rec.get("door_id"), "Unknown")
        uid = _clean_txt(rec.get("door_uid") or rec.get("door_id"), did)
        status_lbl = _normalise_status_label(rec, failed_ids)
        if status_lbl in counts:
            counts[status_lbl] += 1
        rows.append((
            uid if uid != did else did,
            _clean_txt(safe_pdf_display_text(_door_location_text(rec), "Not supplied"), "Not supplied"),
            _clean_txt(_door_type_display(rec)),
            _clean_txt(rec.get("rating"), "Not supplied"),
            status_lbl,
            _clean_txt(_door_verbatim_finding(rec)),
            _clean_txt(_door_verbatim_action(rec, status_lbl)),
            _clean_txt(_door_spec_status(rec, status_lbl)),
            _clean_txt(rec.get("priority") or rec.get("priority_text"), "Not stated"),
            _clean_txt(_door_safety_note(rec, status_lbl)),
            _clean_txt(rec.get("source_page") or rec.get("page"), ""),
        ))

    job_id = _clean_txt(building_info.get("job_id"), "Not supplied")
    survey_date = _clean_txt(building_info.get("survey_date"), "Not stated")
    estimate_date = _clean_txt(building_info.get("estimate_date"), datetime.now(timezone.utc).strftime("%d %b %Y"))
    output_hash = _clean_txt(building_info.get("output_xlsx_sha256") or building_info.get("output_sha256"), "Not calculated")
    std_ref = _clean_txt(building_info.get("estimate_reference_standard") or building_info.get("standard_version"), "BS 8214:2026")
    survey_std = _clean_txt(building_info.get("survey_standard"), "Not stated")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("CTTitle", parent=styles["Title"], fontName=PDF_FONT_BOLD, fontSize=13, leading=16, textColor=colors.HexColor("#1B365D"), alignment=0, spaceAfter=4)
    banner_style = ParagraphStyle("CTBanner", parent=styles["Normal"], fontName=PDF_FONT_BOLD, fontSize=10, leading=12.5, textColor=colors.white, alignment=1)
    normal = ParagraphStyle("CTNormal", parent=styles["Normal"], fontName=PDF_FONT, fontSize=8.2, leading=10.5, textColor=colors.HexColor("#1E293B"))
    hash_style = ParagraphStyle("CTHash", parent=styles["Normal"], fontName=PDF_FONT, fontSize=7.2, leading=9, textColor=colors.HexColor("#334155"))
    head = ParagraphStyle("CTHead", parent=styles["Normal"], fontName=PDF_FONT_BOLD, fontSize=8.0, leading=9.5, textColor=colors.white)
    body_cell = ParagraphStyle("CTBody", parent=styles["Normal"], fontName=PDF_FONT, fontSize=8.0, leading=9.8, textColor=colors.HexColor("#0F172A"))
    sec_style = ParagraphStyle("CTSec", parent=styles["Heading2"], fontName=PDF_FONT_BOLD, fontSize=9.8, leading=12, textColor=colors.HexColor("#1B365D"), spaceBefore=8, spaceAfter=4)

    flow: list = [Paragraph(escape(_brand_operator_name()), title_style)]
    if is_ready:
        banner_text, banner_bg = "CLIENT TENDER PACK — READY FOR CONTRACTOR QS REVIEW", "#1B365D"
    elif is_no_remedials:
        banner_text, banner_bg = "NO REMEDIALS REQUIRED — UNPRICED SURVEY SCHEDULE", "#166534"
    else:
        banner_text, banner_bg = "UNPRICED QS REVIEW PACK — QUOTE BLOCKED (HOLD)", "#991B1B"
    banner_tbl = Table([[Paragraph(escape(banner_text), banner_style)]], colWidths=[806])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(banner_bg)),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    flow.extend([banner_tbl, Spacer(1, 5)])

    meta_left = [
        Paragraph(f"<b>Job Ref:</b> {escape(job_id)} &nbsp;&nbsp; <b>Survey Date:</b> {escape(survey_date)} &nbsp;&nbsp; <b>Estimate Date:</b> {escape(estimate_date)}", normal),
        Paragraph(f"<b>Client / End-User:</b> {escape(_clean_txt(building_info.get('client_company'), 'Not supplied'))} &nbsp;&nbsp; <b>Contractor:</b> {escape(_clean_txt(building_info.get('contractor_company'), 'Not supplied'))}", normal),
        Paragraph(f"<b>Site:</b> {escape(_clean_txt(building_info.get('building_name'), 'Not supplied'))} &nbsp;&nbsp; <b>Jurisdiction:</b> {escape(_clean_txt(building_info.get('jurisdiction'), 'England & Wales'))}", normal),
        Paragraph(f"<b>Survey Standard:</b> {escape(survey_std)} &nbsp;&nbsp; <b>Estimate Reference:</b> {escape(std_ref)}", normal),
        Paragraph(f"<b>Output SHA-256 (client schedule):</b> {escape(output_hash)}", hash_style),
        Paragraph("<b>Status counts:</b> " + " &nbsp; | &nbsp; ".join(f"{k}: {v}" for k, v in counts.items()), normal),
    ]
    if len(output_hash) == 64:
        qr = _QRBlock(json.dumps({"job_ref": job_id, "client_schedule_sha256": output_hash}, separators=(",", ":")), size=70)
        hdr_tbl = Table([[meta_left, qr]], colWidths=[700, 106])
        hdr_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        flow.append(hdr_tbl)
    else:
        flow.extend(meta_left)
    flow.append(Spacer(1, 6))

    if is_ready and totals is not None:
        net_d = q2(totals.get("net_total_gbp", "0.00"), "pdf_net_total")
        vat_d = q2(totals.get("vat_total_gbp", "0.00"), "pdf_vat_total")
        gross_d = q2(totals.get("gross_total_gbp", "0.00"), "pdf_gross_total")
        lab_d = q2(totals.get("labour_gbp", "0.00"), "pdf_labour_total")
        mat_base_d = q2(totals.get("material_base_gbp", "0.00"), "pdf_material_base")
        mat_mk_d = q2(totals.get("material_markup_gbp", "0.00"), "pdf_material_markup")
        mat_tot_d = q2(totals.get("material_total_gbp", "0.00"), "pdf_material_total")
        sf_d = q2(totals.get("site_fee_gbp", "0.00"), "pdf_site_fee")
        vat_mode = str(totals.get("vat_treatment") or building_info.get("vat_treatment") or "standard").lower()
        show_markup = bool(totals.get("client_show_markup", building_info.get("client_show_markup", False)))
        cs_rows = [[Paragraph("<b>Commercial Summary</b>", head), Paragraph("<b>Amount (£)</b>", head)]]
        if show_markup:
            cs_rows.append([Paragraph("Materials (Base)", body_cell), Paragraph(f"£{mat_base_d:,.2f}", body_cell)])
            cs_rows.append([Paragraph("Material Markup", body_cell), Paragraph(f"£{mat_mk_d:,.2f}", body_cell)])
        cs_rows.extend([
            [Paragraph("Materials Total", body_cell), Paragraph(f"£{mat_tot_d:,.2f}", body_cell)],
            [Paragraph("Labour Total", body_cell), Paragraph(f"£{lab_d:,.2f}", body_cell)],
            [Paragraph("Site / Setup Fee", body_cell), Paragraph(f"£{sf_d:,.2f}", body_cell)],
            [Paragraph("<b>Net Total</b>", body_cell), Paragraph(f"<b>£{net_d:,.2f}</b>", body_cell)],
            [Paragraph("VAT Charged", body_cell), Paragraph(f"£{vat_d:,.2f}", body_cell)],
            [Paragraph("<b>Total Payable</b>", body_cell), Paragraph(f"<b>£{gross_d:,.2f}</b>", body_cell)],
        ])
        if vat_mode == "drc_20":
            ind_d = q2(totals.get("indicative_drc_vat_gbp", "0.00"), "pdf_indicative_drc_vat")
            cs_rows.append([Paragraph("Indicative 20% Reverse-Charge VAT (Section 55A)", body_cell), Paragraph(f"£{ind_d:,.2f}", body_cell)])
        cs_tbl = Table(cs_rows, colWidths=[290, 120])
        cs_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B365D")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E0")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        flow.append(cs_tbl)
        if vat_mode == "drc_20":
            flow.extend([Spacer(1, 3), Paragraph(f"<b>{escape(DRC_SECTION_55A_TEXT)}</b>", normal)])
        elif vat_mode == "standard" and building_info.get("cis_mentioned"):
            flow.extend([Spacer(1, 3), Paragraph(
                "<b>CIS Note:</b> Construction Industry Scheme (CIS) was referenced; confirm whether HMRC Domestic Reverse Charge s.55A applies before invoicing. Standard 20% VAT applied pending confirmation.",
                normal,
            )])
        flow.append(Spacer(1, 6))
    else:
        hold_actions = _build_deduped_hold_actions(building_info, records)
        if hold_actions:
            flow.append(Paragraph("Open Hold Register (Unpriced — Resolve Before Release)", sec_style))
            hr_data = [[Paragraph(escape(h), head) for h in ["Door", "Status", "Rating", "Unresolved Item / QS Action", "Page"]]]
            for ar in hold_actions[:40]:
                hr_data.append([
                    Paragraph(escape(_scrub_and_strip_hold(ar[1])), body_cell),
                    Paragraph(escape(_scrub_and_strip_hold(ar[2])), body_cell),
                    Paragraph(escape(_scrub_and_strip_hold(ar[3])), body_cell),
                    Paragraph(escape(_scrub_and_strip_hold(ar[4])), body_cell),
                    Paragraph(escape(_scrub_and_strip_hold(ar[5])), body_cell),
                ])
            if len(hold_actions) > 40:
                hr_data.append([
                    Paragraph("<b>OVERFLOW</b>", body_cell),
                    Paragraph("HOLD", body_cell),
                    Paragraph("—", body_cell),
                    Paragraph(escape(f"... +{len(hold_actions) - 40} more open hold(s) — see Tab 3 QS_Unpriced_Actions"), body_cell),
                    Paragraph("—", body_cell),
                ])
            hr_tbl = Table(hr_data, colWidths=[66, 76, 56, 570, 38], repeatRows=1, splitInRow=0)
            hr_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#991B1B")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#FEF2F2")]),
                ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]))
            flow.extend([hr_tbl, Spacer(1, 6)])

    headers = [
        "Door UID / ID", "Full Location", "Door Type", "Rating", "Status",
        "Recorded finding / observation", "Indicative remedial action (for QS review)",
        "Spec Status", "Priority", "Safety / Access Note", "Page",
    ]
    data = [[Paragraph(escape(value), head) for value in headers]]
    status_styles = []
    max_cell_len = 0
    for r_idx, row in enumerate(rows, start=1):
        bg_hex, fg_hex = _status_pill_color(row[4])
        pill_style = ParagraphStyle(f"Pill{r_idx}", parent=body_cell, fontName=PDF_FONT_BOLD, textColor=colors.HexColor(fg_hex), alignment=1)
        for val in row:
            max_cell_len = max(max_cell_len, len(str(val)))
        data.append([
            Paragraph(escape(str(row[0])), body_cell),
            Paragraph(escape(str(row[1])), body_cell),
            Paragraph(escape(str(row[2])), body_cell),
            Paragraph(escape(str(row[3])), body_cell),
            Paragraph(escape(str(row[4])), pill_style),
            Paragraph(escape(str(row[5])), body_cell),
            Paragraph(escape(str(row[6])), body_cell),
            Paragraph(escape(str(row[7])), body_cell),
            Paragraph(escape(str(row[8])), body_cell),
            Paragraph(escape(str(row[9])), body_cell),
            Paragraph(escape(str(row[10])), body_cell),
        ])
        status_styles.append(("BACKGROUND", (4, r_idx), (4, r_idx), colors.HexColor(bg_hex)))

    flow.append(Paragraph("Client Tender Schedule", sec_style))
    split_in_row = 1 if max_cell_len > 1200 else 0
    table = Table(
        data,
        colWidths=[44, 68, 52, 48, 54, 114, 120, 74, 48, 152, 32],
        repeatRows=1,
        splitInRow=split_in_row,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2C5282")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E0")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        *status_styles,
    ]))
    flow.append(table)

    exclusions_text = (
        "Commercial Exclusions: Excludes asbestos removal / R&D surveys, M&E / fire alarm interface works, "
        "re-decoration, structural/compartmentation alterations, and No-Access re-attendance charges unless expressly itemized."
    )
    signoff_tbl = Table([
        [Paragraph("<b>QS Written Sign-Off</b>", body_cell), Paragraph("<b>Qualification / Registration</b>", body_cell), Paragraph("<b>Signature</b>", body_cell), Paragraph("<b>Date</b>", body_cell)],
        [Paragraph(" ", body_cell), Paragraph(" ", body_cell), Paragraph(" ", body_cell), Paragraph(" ", body_cell)],
    ], colWidths=[240, 220, 220, 126])
    signoff_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#94A3B8")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
        ("TOPPADDING", (0, 1), (-1, 1), 16),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    flow.extend([
        Spacer(1, 8),
        KeepTogether([
            Paragraph(escape(exclusions_text), normal),
            Spacer(1, 6),
            signoff_tbl,
        ]),
    ])

    doc = SimpleDocTemplate(
        output_path, pagesize=landscape(A4), leftMargin=18, rightMargin=18,
        topMargin=18, bottomMargin=78, title="Client Tender Pack — Stage 1 Desktop Estimating Aid",
        author=_brand_operator_name(), subject="Survey-derived tender preparation schedule",
    )

    def sample_watermark(canv, _doc):
        if not building_info.get("is_trial"):
            return
        canv.saveState()
        canv.setFillColor(colors.HexColor("#B91C1C"))
        canv.setFillAlpha(0.17)
        canv.setFont(PDF_FONT_BOLD, 24)
        page_width, page_height = landscape(A4)
        canv.translate(page_width / 2, page_height / 2)
        canv.rotate(34)
        canv.drawCentredString(0, 0, "FREE TRIAL SAMPLE — NOT FOR TENDER SUBMISSION")
        canv.restoreState()

    doc.build(
        flow,
        onFirstPage=sample_watermark,
        onLaterPages=sample_watermark,
        canvasmaker=lambda *args, **kwargs: _QRFooterCanvas(*args, jurisdiction=building_info.get("jurisdiction"), **kwargs),
    )

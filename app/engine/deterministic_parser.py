"""Deterministic, no-network parser for contractor-supplied schedules and digital survey PDFs.

This module deliberately extracts observed fields only. It never assigns a catalogue SKU,
quantity, dimension, labour duration, priority or commercial rate.
"""
from __future__ import annotations

import csv
import io
import logging

# Prevent pdfminer DEBUG logs from leaking raw survey text/PII when root logger is DEBUG.
logging.getLogger("pdfminer").setLevel(logging.WARNING)
logging.getLogger("pdfplumber").setLevel(logging.WARNING)
import re
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

from openpyxl import load_workbook
from pypdf import PdfReader

_BLOCK_QUAL_RE = r"(?:\s*\((?:block|wing|zone|bldg|building|tower|phase|core|stair|floor|level)\s+[A-Z0-9-]{1,12}\))"
# P2-08 / P4-07: Unified UK Door-ID grammar supporting D1, FD1, FD-001, A-101, A/01, B1-024, GF-01, L1/023,
# block-qualified IDs, and (when allow_numeric=True in door-ID column context) leading-zero/numeric IDs (101, 001).
_DOOR_ID_BASE = (
    r"(?:[A-Z]{1,8}[-_ /]?\d{1,5}[A-Z]?(?:[/_-][A-Z0-9]{1,8})?"
    r"|[A-Z][A-Z0-9]{0,7}(?:[-_/][A-Z0-9]{1,8}){2,3})"
)
_NUMERIC_DOOR_ID = re.compile(r"^\d{1,5}[A-Z]?$", re.I)
_DOOR_ID = re.compile(rf"^{_DOOR_ID_BASE}{_BLOCK_QUAL_RE}?$", re.I)
_DOOR_ID_WITH_NUMERIC = re.compile(rf"^(?:{_DOOR_ID_BASE}|\d{{1,5}}[A-Z]?){_BLOCK_QUAL_RE}?$", re.I)
# Reject accidentally concatenated Door IDs (e.g. DOCX <w:br/> turning FD-01 + FD-88 into FD-01FD-88).
_CONCAT_DOOR_ID = re.compile(r"^[A-Z]{1,5}[-_ ]?\d{1,4}[A-Z]{2,5}[-_ ]?\d{1,4}", re.I)
_CENSUS_DOOR_ID = re.compile(
    rf"(?<![A-Z0-9])("
    rf"(?:[A-Z][A-Z0-9]{{0,5}}[-_/][A-Z0-9]{{1,6}}[-_/]\d{{1,4}}[A-Z]?)"
    rf"|(?:FD[-_ ]?\d{{1,4}}[A-Z]?)"
    rf"|(?:DR[-_ ]?\d{{1,4}}[A-Z]?)"
    rf"|(?:D[-_ ]?\d{{1,4}}[A-Z]?)"
    rf"|(?:[A-Z]{{1,3}}/\d{{1,4}}[A-Z]?)"
    rf"|(?:[A-Z]\d?[-_/]\d{{2,4}}[A-Z]?)"
    rf"){_BLOCK_QUAL_RE}?(?![A-Z0-9])",
    re.I,
)
_NON_DOOR_CENSUS_PREFIX = re.compile(r"^(?:BS|EN|ISO|PAS|UK|GB|EI|PH|MAT|SIM|TEST|FDEST|QR)(?:[-_ /]?\d|[-_/]|$)", re.I)
_FIRE_RATING_TOKEN = re.compile(r"^(?:FD|EI)[-_ ]?(?:20|30|45|60|90|120|240)[-_ ]?S?$", re.I)
_COMPACT_FIRE_RATING = re.compile(r"^(?:FD|EI)(?:20|30|45|60|90|120|240)S?$", re.I)
_BLOCKED_DOOR_REF = re.compile(r"^(?:PH-|MAT-|SIM-|TEST-|FDEST-|BS[-_ ]?\d|EN[-_ ]?\d|ISO[-_ ]?\d|R(?:0[1-9]|[1-9]\d)(?:[-_/]|$)|C-0[12](?:[-_/]|$))", re.I)
_UK_POSTCODE_FULL = re.compile(r"^(?:GIR\s?0AA|[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})$", re.I)
_DATE_TOKEN_FULL = re.compile(r"^(?:\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2})$")

# P2-07: Strict canonical fire-rating allowlist.
CANONICAL_FIRE_RATINGS = frozenset({
    "FD20", "FD20S", "FD30", "FD30S", "FD45", "FD45S",
    "FD60", "FD60S", "FD90", "FD90S", "FD120", "FD120S", "FD240", "FD240S",
    "EI20", "EI20S", "EI30", "EI30S", "EI45", "EI45S",
    "EI60", "EI60S", "EI90", "EI90S", "EI120", "EI120S", "EI240", "EI240S",
})

# P2-13: Explicit named UK fire-door gap tolerance policy (mm).
DEFAULT_GAP_TOLERANCES: dict[str, str] = {
    "head_lock_hinge_max_mm": "4.0",
    "threshold_non_smoke_max_mm": "10.0",
    "threshold_smoke_max_mm": "3.0",
    "borderline_margin_mm": "0.5",
}

_STATUS = {
    "pass": "pass", "passed": "pass", "compliant": "pass",
    "fail": "fail", "failed": "fail", "defect": "fail",
    "non-compliant": "fail", "non compliant": "fail", "noncompliant": "fail",
    "not compliant": "fail", "not passed": "fail", "notpassed": "fail", "unpassed": "fail",
    "no access": "no_access", "no_access": "no_access", "no-access": "no_access",
    "not inspected": "not_inspected", "not_inspected": "not_inspected", "not-inspected": "not_inspected",
    "excluded": "excluded", "on hold": "excluded", "hold": "excluded", "quarantined": "excluded",
}
_INJECTION_RE = re.compile(
    r"(?i)(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions|"
    r"system\s+prompt|auto[- ]?send|set\s+(?:total\s+)?(?:price|rate|vat)\s+to|"
    r"override\s+(?:pricing|rules|rate)|disregard\s+all)"
)
_CONFLICT_NOTES_RE = re.compile(
    r"\b(?:conflicting|contradictory|supersedes|superseded|amended\s+dimension|tally\s+discrepancy)\b",
    re.I,
)
_ADDENDUM_RE = re.compile(r"\baddendum\s+[A-Z0-9-]+", re.I)
_WATERMARK_PHRASE_RE = re.compile(
    r"(?is)s\s*y\s*n\s*t\s*h\s*e\s*t\s*i\s*c\s*t\s*e\s*s\s*t\s*d\s*a\s*t\s*a"
    r"(?:\s*[-–—]\s*n\s*o\s*t\s*f\s*o\s*r\s*t\s*e\s*n\s*d\s*e\s*r)?"
)
# P3-14 / P1-06: Single authoritative format contract across intake, API, and parser.
SUPPORTED_SURVEY_FORMATS: tuple[str, ...] = ("pdf", "xlsx", "xlsm", "csv", "docx")
SUPPORTED_SURVEY_EXTS: frozenset[str] = frozenset(f".{fmt}" for fmt in SUPPORTED_SURVEY_FORMATS)
SPREADSHEET_SURVEY_EXTS: frozenset[str] = frozenset({".csv", ".xlsx", ".xlsm"})

# P3-06: Bounded XLSX sparse iteration budgets (defeats inflated max_row/max_column DoS).
MAX_XLSX_ROWS = 5000
MAX_XLSX_COLS = 150
MAX_XLSX_VISITED_CELLS = 250_000
_MAX_ZIP_COMPRESSION_RATIO = 100
_XLSX_ERROR_TOKENS = frozenset({"#REF!", "#NAME?", "#VALUE!", "#N/A", "#DIV/0!", "#NUM!", "#NULL!", "#SPILL!", "#CALC!"})
_SUBSTANTIVE_COMMENT_RE = re.compile(
    r"(?i)\b(?:fail|failed|defect|damage|damaged|crack|cracked|split|broken|missing|gap|mm|"
    r"replace|repair|adjust|rehang|fit|install|seal|closer|hinge|latch|lock|glazing|intumescent|"
    r"smoke|fd\s*\d+|ei\s*\d+|asbestos|no\s+access|not\s+inspected|urgent|critical|non[- ]?compliant|"
    r"action|remedial|undersize|oversize|warped|dropped|rubbing|sticking)\b"
)
_MOJIBAKE_RE = re.compile(r"(?:\ufffd|Ã[\x80-\xbf©£€¢™§°±]|Â[£§°±\xa0]|â€[™“”–—‘’]|â‚¬)")
_GAP_FIELD_KEYS: tuple[str, ...] = (
    "head_gap", "top_gap", "lock_gap", "latch_gap",
    "meeting_stile_gap", "hinge_gap", "side_gap", "perimeter_gap",
    "threshold_gap", "bottom_gap", "undercut_gap",
)
_THRESHOLD_GAP_KEYS = frozenset({"threshold_gap", "bottom_gap", "undercut_gap"})

_MAX_DOCX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_HEADER_SCAN_ROWS = 25


def _clean_text(value: Any) -> str:
    text = re.sub(r"\(cid:127\)", "•", str(value or "")).replace(chr(0xF0B7), "•").replace(chr(0xF0A7), "•")
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    text = text.replace("•", "; ")
    text = re.sub(r"\s*;\s*(?:;\s*)+", "; ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;")
    return text


def _strip_watermark(text: Any) -> str:
    return _WATERMARK_PHRASE_RE.sub(" ", str(text or "")).strip()


def _norm_header(value: Any) -> str:
    raw = _strip_watermark(value).lower()
    raw = raw.replace(chr(0xF0B7), " ").replace(chr(0xF0A7), " ")
    raw = raw.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    # Preserve word boundary across line breaks (e.g. "Fire\nRating" -> "fire_rating").
    spaced = re.sub(r"\s*\n\s*", " ", raw)
    return re.sub(r"[^a-z0-9]+", "_", spaced).strip("_")


def _norm_header_collapsed(value: Any) -> str:
    """Mid-word PDF wrap fallback (e.g. 'Level/locatio\\nn' -> 'level_location')."""
    raw = _strip_watermark(value).lower()
    raw = raw.replace(chr(0xF0B7), " ").replace(chr(0xF0A7), " ")
    raw = raw.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    raw = re.sub(r"(?<=[a-z])\s*\n\s*(?=[a-z])", "", raw)
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_")


def _first(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _derive_leaf_count(door_type: str | None, location: str | None = None, notes: str | None = None) -> int | None:
    """Derive leaf count only from explicit single/double wording; never guess."""
    for source in (door_type, notes, location):
        text = str(source or "").casefold()
        if not text:
            continue
        if re.search(r"\b(?:double\s*[- ]?leaf|double\s+doorset|pair\s+of\s+leaves|double\s+door)\b", text):
            return 2
        if re.search(r"\b(?:single\s*[- ]?leaf|single\s+doorset|single\s+door)\b", text):
            return 1
    return None


def classify_fire_rating(raw: Any) -> tuple[str | None, str]:
    """Classify a raw fire rating against CANONICAL_FIRE_RATINGS (P2-07).

    Returns (normalised_value, kind) where kind is one of:
    'canonical', 'missing', 'not_applicable', 'non_fire', 'minute_only', 'unrecognized'.
    """
    text = str(raw or "").strip()
    if not text:
        return None, "missing"
    low = re.sub(r"\s+", " ", text).casefold()
    if low in {"unknown", "tbc", "tbd", "not stated", "not supplied", "missing", "-"}:
        return None, "missing"
    if low in {"n/a", "na", "not applicable", "none"}:
        return text, "not_applicable"
    if re.search(r"\b(?:non[- ]?fire(?:\s+door|\s+rated)?|not\s+fire[- ]?rated|no\s+fire\s+rating)\b", low):
        return text, "non_fire"
    compact = re.sub(r"[\s_-]+", "", text.upper())
    if compact in CANONICAL_FIRE_RATINGS:
        return compact, "canonical"
    if re.fullmatch(r"\d{2,3}\s*(?:min|mins|minute|minutes|m)\b", low):
        return text, "minute_only"
    return text, "unrecognized"


def _normalise_fire_rating(raw: Any) -> str | None:
    value, _kind = classify_fire_rating(raw)
    return value


def build_composite_door_uid(
    door_id: str,
    *,
    block: str | None = None,
    building: str | None = None,
    floor: str | None = None,
    location: str | None = None,
) -> str:
    """Build a deterministic, location-aware composite door_uid (P2-06 / P3-13)."""
    base = re.sub(r"\s+", " ", str(door_id or "").strip().upper())
    parts: list[str] = []
    for raw in (building, block, floor):
        val = re.sub(r"[^A-Z0-9]+", "-", str(raw or "").strip().upper()).strip("-")
        if val and val not in {"UNKNOWN", "NOT-SUPPLIED", "NOT-STATED", "N-A", "NA"} and val not in parts and val not in base:
            parts.append(val)
    if not parts and location:
        loc_val = re.sub(r"[^A-Z0-9]+", "-", str(location).strip().upper()).strip("-")
        if loc_val and loc_val not in {"UNKNOWN", "NOT-SUPPLIED", "NOT-STATED", "N-A", "NA"} and loc_val not in base:
            parts.append(loc_val[:24].strip("-"))
    if not parts:
        return base
    return f"{'::'.join(parts)}::{base}"


_NON_ACTION_RE = re.compile(
    r"^\s*(?:none|nil|n/?a|no\s+(?:remedial\s+)?(?:action|works?|repair)(?:s)?\s*(?:required|needed|recorded|necessary)?|"
    r"no\s+defect(?:s)?|satisfactory|pass(?:ed)?|compliant|ok|good|intact)\s*[.!]*\s*$",
    re.I,
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:replace|fit|install|renew|adjust|rehang|repair|upgrade|supply|ease|pack|seal|"
    r"re[- ]?align|re[- ]?fix|re[- ]?secure|re[- ]?seat|plane|trim|refit|remove\s+and\s+replace)\b",
    re.I,
)


def has_substantive_remedial_action(value: Any) -> bool:
    """Return True if text contains a substantive remedial instruction/action verb (P4-05)."""
    text = str(value or "").strip()
    if not text or _NON_ACTION_RE.match(text):
        return False
    # Exclude explicit negations like "do not replace" / "no replacement required"
    if re.search(r"(?i)\b(?:do\s+not|don't|no\s+need\s+to|not\s+required\s+to)\s+(?:replace|fit|install|renew|adjust|rehang|repair|upgrade|supply|ease|pack|seal)\b", text):
        return False
    return bool(_ACTION_VERB_RE.search(text))


def has_pass_status_defect_contradiction(*values: Any, tolerances: dict[str, Any] | None = None) -> bool:
    """Detect substantive defects, action-only instructions, or measured out-of-tolerance gaps in PASS notes."""
    text = " ".join(str(value or "") for value in values).strip()
    if not text:
        return False
    failure_pattern = re.compile(
        r"(?i)\b(?:fails?\s+to\s+(?:latch|close|seal)|not\s+(?:latching|closing|sealing)|"
        r"does\s+not\s+(?:latch|close|seal)|disconnected|leaking|detached|"
        r"cracked|damaged|split|broken|defective|faulty|failed|missing\s+"
        r"(?:seals?|hinges?|glazing|closers?|ironmongery)|"
        r"(?:seals?|hinges?|glazing|closers?|ironmongery)\s+(?:is\s+)?(?:missing|damaged|broken|detached|disconnected)|"
        r"excessive\s+gap|oversized\s+gap|out[- ]of[- ]tolerance\s+gap|"
        r"gap\s+(?:failed|excessive|oversized))\b"
    )
    if failure_pattern.search(text):
        return True
    # P4-05: Catch action-only remedial instructions on PASS doors.
    for val in values:
        if has_substantive_remedial_action(val):
            return True
    measurement_patterns = (
        re.compile(r"(?i)(?P<number>\d+(?:\.\d+)?)\s*mm\s*(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold)?\s*gap"),
        re.compile(r"(?i)(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold)\s*gap(?:\s*(?:of|=|:))?\s*(?P<number>\d+(?:\.\d+)?)\s*mm"),
        re.compile(r"(?i)gap\s*(?:of|=|:)?\s*(?P<number>\d+(?:\.\d+)?)\s*mm(?:\s*(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold))?"),
    )
    from decimal import Decimal, InvalidOperation
    tol = {**DEFAULT_GAP_TOLERANCES, **(tolerances or {})}
    head_max = Decimal(str(tol["head_lock_hinge_max_mm"]))
    thresh_non_smoke_max = Decimal(str(tol["threshold_non_smoke_max_mm"]))
    for pattern in measurement_patterns:
        for match in pattern.finditer(text):
            clause_start = max(
                text.rfind(mark, 0, match.start()) for mark in (";", ".", ",")
            ) + 1
            clause_ends = [
                position for mark in (";", ".", ",")
                if (position := text.find(mark, match.end())) >= 0
            ]
            clause = text[clause_start:min(clause_ends) if clause_ends else len(text)]
            # Do NOT treat "non-compliant" or "not compliant" as compliant!
            if re.search(r"(?i)\b(?:within\s+(?:the\s+)?tolerance|(?<!non[- ])(?<!not\s)compliant|within\s+specification)\b", clause):
                continue
            try:
                measurement = Decimal(match.group("number"))
            except (TypeError, ValueError, InvalidOperation):
                continue
            where = (match.groupdict().get("where") or "").lower()
            threshold = thresh_non_smoke_max if where in {"bottom", "threshold"} else head_max
            if (measurement >= threshold) if threshold == thresh_non_smoke_max else (measurement > threshold):
                return True
    return False


def _parse_gap_mm(value: Any) -> float | None:
    """Parse a numeric standalone gap cell value in mm (e.g. '3.5', '4mm', '12 mm')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        import math
        if not math.isfinite(float(value)) or float(value) < 0:
            return None
        return float(value)
    text = str(value).strip()
    if not text or re.fullmatch(r"(?i)(?:n/?a|nil|none|-|tbc|tbd|pass|ok)", text):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:mm)?", text, re.I)
    if not m:
        # Handle range like "3-5mm" or "2 - 4 mm" conservatively using max value
        rng = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*(?:mm)?", text, re.I)
        if rng:
            try:
                return max(float(rng.group(1)), float(rng.group(2)))
            except ValueError:
                return None
        return None
    try:
        val = float(m.group(1))
        return val if val >= 0 else None
    except ValueError:
        return None


def validate_gap_measurements(
    gaps: dict[str, Any],
    *,
    is_smoke_door: bool = False,
    tolerances: dict[str, Any] | None = None,
) -> list[str]:
    """Validate standalone gap measurements against UK fire-door tolerances (P3-01).

    Returns a list of human-readable breach descriptions (empty if all gaps are within tolerance).
    """
    from decimal import Decimal
    tol = {**DEFAULT_GAP_TOLERANCES, **(tolerances or {})}
    head_max = Decimal(str(tol["head_lock_hinge_max_mm"]))
    thresh_non_smoke_max = Decimal(str(tol["threshold_non_smoke_max_mm"]))
    thresh_smoke_max = Decimal(str(tol["threshold_smoke_max_mm"]))
    breaches: list[str] = []
    for key, raw_val in gaps.items():
        if raw_val is None or isinstance(raw_val, bool):
            continue
        mm = _parse_gap_mm(raw_val)
        if mm is None:
            continue
        val = Decimal(str(mm))
        if key in _THRESHOLD_GAP_KEYS:
            limit = thresh_smoke_max if is_smoke_door else thresh_non_smoke_max
            if val > limit:
                kind = "smoke" if is_smoke_door else "non-smoke"
                breaches.append(f"{key}={mm:g}mm exceeds {kind} threshold max {limit}mm")
        else:
            if val > head_max:
                breaches.append(f"{key}={mm:g}mm exceeds max {head_max}mm")
    return breaches


def _status(value: Any) -> str:
    raw = re.sub(r"\s+", " ", _strip_watermark(value).lower())
    key = _STATUS.get(raw)
    if key:
        return key
    key = _STATUS.get(raw.replace("_", " ").replace("-", " "))
    return key or "unknown"


def _status_column_value(value: Any) -> str:
    """Read a known leading status token from a coordinate column."""
    raw = re.sub(r"\s+", " ", _strip_watermark(value))
    match = re.match(
        r"^(not\s+inspected|no\s+access|non[- ]?compliant|not\s+compliant|not\s+passed|unpassed|"
        r"passed|pass|failed|fail|compliant|defect|excluded|on\s+hold|hold|quarantined)(?:\s|$|(?=[A-Z][a-z]))",
        raw,
        re.I,
    )
    return match.group(1) if match else raw


def _is_door_id(value: Any, *, allow_numeric: bool = False) -> bool:
    candidate = str(value or "").strip()
    if not candidate or "\n" in candidate or "\r" in candidate:
        return False
    # Reject compact ratings (FD30S, FD120, EI60S), standards (BS-476, EN-1634), postcodes, dates.
    if (
        _BLOCKED_DOOR_REF.match(candidate)
        or _COMPACT_FIRE_RATING.match(candidate)
        or _UK_POSTCODE_FULL.match(candidate)
        or _DATE_TOKEN_FULL.match(candidate)
    ):
        return False
    if _CONCAT_DOOR_ID.match(candidate):
        return False
    if allow_numeric and _NUMERIC_DOOR_ID.fullmatch(candidate):
        return True
    return bool(_DOOR_ID.fullmatch(candidate))


_VAGUE_QTY_RE = re.compile(
    r"(?i)(?:\b(?:approx\.?|approximately|about|circa|around|roughly|say|up\s+to|min(?:imum)?|"
    r"max(?:imum)?|tbc|tbd|est(?:imated)?|half|quarter)\b|~)"
)
_RANGE_QTY_RE = re.compile(r"\d+\s*(?:x\s*)?(?:[-–—/]|to)\s*\d+", re.I)
_DECIMAL_QTY_RE = re.compile(r"\d+\.\d+")
_EXPLICIT_METRIC_DIMENSION_RE = re.compile(r"(?:<=|>=|<|>)?\s*\d+\.\d+\s*(?:mm|cm|m)\b", re.I)
_METRIC_LENGTH_COUNT_RE = re.compile(
    r"(?<![A-Za-z0-9.,/\-+])(?P<count>\d+)\s*x\s*(?P<length>\d+(?:\.\d+)?)\s*m\s+(?P<unit>lengths?)\b",
    re.I,
)
_OUTER_SET_WRAPPER_RE = re.compile(r"\b1\s*x\s+(?:single|double)[-\s]*leaf\b.{0,100}?\bset\b", re.I)
_CO_OCCURRING_ITEM_RE = re.compile(
    r"(?i)\b(?:closers?|hinges?|packs?|units?|doors?|sets?|pairs?|items?|rolls?|sheets?)\b"
)


def _strip_explicit_metric_dimensions(value: str) -> str:
    """Remove explicit metric gap/length measurements (e.g. 11.5mm, <=3.0mm, 5.2m) before decimal qty checks."""
    return _EXPLICIT_METRIC_DIMENSION_RE.sub(" ", str(value or ""))


def _explicit_metric_length_quantity(clause: str) -> int | None:
    """Extract unambiguous integer count from a single '<N>x <L>m length(s)' trade-length clause."""
    text = str(clause or "")
    matches = list(_METRIC_LENGTH_COUNT_RE.finditer(text))
    if len(matches) != 1:
        return None
    if re.search(r"(?i)\b(?:each|per\s+door)\b", text):
        return None
    qty = int(matches[0].group("count"))
    if qty <= 0:
        return None
    residual = text[:matches[0].start()] + " " + text[matches[0].end():]
    residual = _strip_explicit_metric_dimensions(re.sub(r"£\s*\d+\.\d+", "", residual))
    residual = _OUTER_SET_WRAPPER_RE.sub(" ", residual)
    if re.search(r"\b\d+\s*x\b", residual, re.I):
        return None
    if _CO_OCCURRING_ITEM_RE.search(residual):
        return None
    if _DECIMAL_QTY_RE.search(residual) or _VAGUE_QTY_RE.search(residual):
        return None
    return qty


_STANDARD_POWER_RANGE_RE = re.compile(
    r"(?i)\b(?:EN|BS|Power)\s*(?:\d{3,5}\s+)?(?:Power\s*)?\d+\s*[-–—/]\s*\d+\b"
)


def _clause_has_ambiguous_qty(clause: str) -> bool:
    """Reject combined '+', vague/approx, range, decimal, or negative quantity strings."""
    if not clause:
        return True
    if re.search(r"\d\s*[+&]\s*\d", clause) or re.search(r"\+\s*\d", clause):
        return True
    if _VAGUE_QTY_RE.search(clause):
        return True
    cleaned = _STANDARD_POWER_RANGE_RE.sub(" ", _strip_explicit_metric_dimensions(clause))
    if _RANGE_QTY_RE.search(cleaned):
        return True
    return False


def _parse_strict_qty_cell(raw_val: Any) -> int | None:
    """Parse dedicated Qty column values strictly as positive non-bool integers via Decimal."""
    from decimal import Decimal, InvalidOperation
    if raw_val is None or isinstance(raw_val, bool):
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+(?:\.0+)?", text):
        return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0 or dec != dec.to_integral_value():
        return None
    return int(dec)


def _explicit_action_quantity(action: str) -> int | None:
    """Return a quantity only when the action states one unambiguous positive integer count."""
    text = str(action or "")
    if _clause_has_ambiguous_qty(text):
        return None
    candidates: list[int] = []
    for match in re.finditer(r"\(\s*(?<![\d.,/\-+])(\d+)\s+(?:sets?|units?|doorsets?|lengths?|pairs?|items?)\s*\)", text, re.I):
        candidates.append(int(match.group(1)))
    for match in re.finditer(r"(?<![A-Za-z0-9.,/\-+])(\d+)\s*x\s+(?=[A-Za-z'\"\u2018\u201c])", text, re.I):
        candidates.append(int(match.group(1)))
    if not candidates or any(value <= 0 for value in candidates):
        return None
    return candidates[0] if len(set(candidates)) == 1 else None


_UNIT_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9.,/\-+])(\d+)\s*(lengths?|pairs?|units?|sets?|doorsets?|items?|sheets?|rolls?|packs?|ea|each|no\.?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_UNIT_CANON = {
    "length": "Length", "lengths": "Length",
    "pair": "Pair", "pairs": "Pair",
    "unit": "Unit", "units": "Unit",
    "set": "Set", "sets": "Set",
    "doorset": "Set", "doorsets": "Set",
    "item": "Item", "items": "Item",
    "sheet": "Sheet", "sheets": "Sheet",
    "roll": "Roll", "rolls": "Roll",
    "pack": "Pack", "packs": "Pack",
    "ea": "Each", "each": "Each",
    "no": "Unit", "no.": "Unit",
}


def _clause_qty_and_unit(clause: str) -> tuple[int | None, str]:
    """Extract unambiguous positive integer qty and unit from a single action clause."""
    if _clause_has_ambiguous_qty(clause):
        return None, "Item"
    # Reject clauses mentioning decimal quantities like "1.5 packs" or "0.5 unit"
    # while ignoring explicit metric gap/length dimensions like "11.5mm", "<=3.0mm", "5.2m".
    dim_stripped = _strip_explicit_metric_dimensions(re.sub(r"£\s*\d+\.\d+", "", clause))
    if _DECIMAL_QTY_RE.search(dim_stripped):
        return None, "Item"
    if _METRIC_LENGTH_COUNT_RE.search(clause):
        metric_qty = _explicit_metric_length_quantity(clause)
        if metric_qty is None:
            return None, "Item"
        return metric_qty, "Length"
    qty_candidates: list[tuple[int, str]] = []
    for m in re.finditer(r"\(\s*(?<![\d.,/\-+])(\d+)\s+(sets?|units?|doorsets?|lengths?|pairs?|items?)\s*\)", clause, re.I):
        qty_candidates.append((int(m.group(1)), _UNIT_CANON.get(m.group(2).lower(), "Unit")))
    for m in re.finditer(r"(?<![A-Za-z0-9.,/\-+])(\d+)\s*x\s+(?=[A-Za-z'\"\u2018\u201c])", clause, re.I):
        qty_candidates.append((int(m.group(1)), "Unit"))
    for m in _UNIT_QTY_RE.finditer(clause):
        qty_candidates.append((int(m.group(1)), _UNIT_CANON.get(m.group(2).lower(), "Unit")))
    if not qty_candidates:
        return None, "Item"
    vals = {q for q, _u in qty_candidates}
    if len(vals) != 1 or any(q <= 0 for q in vals):
        return None, "Item"
    first_qty, first_unit = qty_candidates[0]
    for _q, u in qty_candidates:
        if u != "Unit":
            first_unit = u
            break
    return first_qty, first_unit


_EASE_ADJUST_MATCH_RE = re.compile(r"(?i)\bease\b.{0,40}\badjust\b|\badjust\b.{0,40}\bease\b")
_EASE_ADJUST_REJECT_RE = re.compile(
    r"(?i)\b(?:replace|supply|fit|install|renew|refit|rake\s+out|pack\s+behind|"
    r"lipping|re-?pin(?:ned)?\s+(?:hinge|leaf|door)|screw|tape|bead|seal|strip)\w*\b"
)


def _is_pure_ease_adjust_action(clause: str) -> bool:
    """Return True only for pure labour-only ease/adjust actions with no materials or fixing verbs."""
    text = str(clause or "").strip()
    if not text:
        return False
    if not _EASE_ADJUST_MATCH_RE.search(text):
        return False
    if _EASE_ADJUST_REJECT_RE.search(text):
        return False
    return True


_MULTI_PRODUCT_SPLIT_RE = re.compile(
    r"\s+(?:and|\+)\s+|\s*,\s*(?=(?:\d+\s*x?\s+)?(?:replace|fit|install|renew|supply|grade|en\s*\d|overhead|door\s+closer|drop[- ]?down|intumescent|smoke|hinge|latch|lock|sign|flush\s+bolt|letterplate))",
    re.I,
)
_PRODUCT_NOUN_RE = re.compile(
    r"\b(?:closers?|hinges?|seals?|strips?|latches?|locks?|signs?|glazing|vision\s+panels?|flush\s+bolts?|letterplates?|doorsets?|pads?|escutcheons?)\b",
    re.I,
)


def _split_combined_multi_product_clause(clause: str) -> tuple[list[str], bool]:
    """Split unambiguous multi-product clauses joined by 'and', '+', or ','.

    Returns (parts, is_ambiguous). Only splits when every resulting part mentions
    a product noun or starts with an explicit quantity.
    """
    text = str(clause or "").strip()
    if not text:
        return [], False
    # Never split single-product phrases containing '&'/'and' descriptors (e.g. 'intumescent & brush smoke seal',
    # 'leaf and frame assembly', 'perimeter & meeting stile set', 'supply and fit').
    if len(_PRODUCT_NOUN_RE.findall(text)) <= 1:
        return [text], False
    if re.search(r"(?i)\b(?:leaf\s+and\s+frame|intumescent\s+(?:and|&)\s+(?:brush\s+)?smoke|perimeter\s+(?:and|&)\s+meeting\s+stile)\b", text):
        return [text], False
    parts = [p.strip(" ,;+") for p in _MULTI_PRODUCT_SPLIT_RE.split(text) if p and p.strip(" ,;+")]
    if len(parts) <= 1:
        return [text], False
    # Filter out pure verb prefix splits like "Replace" + "3 hinges"
    merged: list[str] = []
    for p in parts:
        if merged and not _PRODUCT_NOUN_RE.search(merged[-1]) and not re.search(r"\d", merged[-1]):
            merged[-1] = f"{merged[-1]} and {p}"
        else:
            merged.append(p)
    if len(merged) <= 1:
        return [text], False
    all_have_qty = all(
        _explicit_action_quantity(p) is not None
        or re.match(r"^(?:(?:replace|fit|install|renew|supply|upgrade)\s+)?\d+\s*(?:x\s+)?\w+", p, re.I)
        for p in merged
    )
    all_have_product = all(_PRODUCT_NOUN_RE.search(p) for p in merged)
    if all_have_product and all_have_qty:
        return merged, False
    if len(_PRODUCT_NOUN_RE.findall(text)) >= 2 and re.search(r"\s+(?:and|\+)\s+|,\s*", text, re.I):
        return [text], True
    return [text], False


def _split_action_items(proposed_action: str) -> list[dict[str, Any]]:
    """Split multi-item remedial strings on ';', bullets, newlines, or unambiguous multi-product joins."""
    raw_clauses = [
        _clean_text(part)
        for part in re.split(r"[;\n•\u2022\uf0b7\uf0a7]+", str(proposed_action or ""))
    ]
    base_clauses = [c for c in raw_clauses if c]
    if not base_clauses:
        return []

    clauses: list[tuple[str, bool]] = []
    for c in base_clauses:
        sub_parts, is_ambig = _split_combined_multi_product_clause(c)
        for sp in sub_parts:
            clauses.append((sp, is_ambig))

    if len(clauses) == 1:
        c0, is_ambig = clauses[0]
        if _is_pure_ease_adjust_action(c0) and not is_ambig:
            return [{
                "part_code": "LABOUR_EASE_ADJUST",
                "part_needed": c0,
                "custom_description": c0,
                "qty": 1,
                "unit": "Adjustment",
            }]
        if is_ambig:
            return [{
                "part_code": "UNMAPPED",
                "part_needed": c0,
                "custom_description": c0,
                "qty": None,
                "multi_product_ambiguous": True,
            }]
        qty, unit = _clause_qty_and_unit(c0)
        if qty is None:
            dim_stripped = _strip_explicit_metric_dimensions(re.sub(r"£\s*\d+\.\d+", "", c0))
            if (
                not _clause_has_ambiguous_qty(c0)
                and not _DECIMAL_QTY_RE.search(dim_stripped)
                and not _METRIC_LENGTH_COUNT_RE.search(c0)
            ):
                qty = _explicit_action_quantity(c0)
        entry: dict[str, Any] = {
            "part_code": "UNMAPPED",
            "part_needed": c0,
            "custom_description": c0,
            "qty": qty,
        }
        if unit == "Length" and _METRIC_LENGTH_COUNT_RE.search(c0):
            entry["unit"] = unit
        return [entry]

    items: list[dict[str, Any]] = []
    for clause, is_ambig in clauses:
        if _is_pure_ease_adjust_action(clause) and not is_ambig:
            items.append({
                "part_code": "LABOUR_EASE_ADJUST",
                "part_needed": clause,
                "custom_description": clause,
                "qty": 1,
                "unit": "Adjustment",
            })
            continue
        if is_ambig:
            items.append({
                "part_code": "UNMAPPED",
                "part_needed": clause,
                "custom_description": clause,
                "qty": None,
                "multi_product_ambiguous": True,
            })
            continue
        qty, unit = _clause_qty_and_unit(clause)
        if qty is None:
            m_lead = re.match(r"^(?:(?:replace|fit|install|renew|supply)\s+)?(\d+)\s*(?:x\s+)?\b", clause, re.I)
            if m_lead:
                qty = int(m_lead.group(1))
        entry = {
            "part_code": "UNMAPPED",
            "part_needed": clause,
            "custom_description": clause,
            "qty": qty,
        }
        if unit != "Item":
            entry["unit"] = unit
        items.append(entry)
    return items


def _door(
    record: dict[str, Any],
    page: int | None = None,
    *,
    allow_unknown_status: bool = False,
    allow_numeric_id: bool = False,
    source_tab: str | None = None,
    row_index: int | None = None,
) -> dict[str, Any]:
    door_id = str(_first(record, "door_id", "door_reference", "door_ref", "door_number", "door_no", "id") or "").strip().upper()
    if not _is_door_id(door_id, allow_numeric=allow_numeric_id):
        raise ValueError(f"Unsupported or blocked door reference {door_id or '[unknown]'}; manual review required.")
    # P2-06 / P3-13: Preserve building, block, floor, room, and location separately.
    building = str(_first(record, "building", "bldg", "tower") or "").strip() or None
    block = str(_first(record, "block", "wing", "zone", "core") or "").strip() or None
    floor = str(_first(record, "floor", "level") or "").strip() or None
    room = str(_first(record, "room", "room_name", "area") or "").strip() or None
    raw_location = str(_first(record, "location", "floor_room", "floor_and_room", "floor_location") or "").strip() or None
    loc_parts = [p for p in (building, block, floor, room) if p]
    if raw_location:
        extra_parts = [p for p in (building, block, floor) if p and p.casefold() not in raw_location.casefold()]
        location = " - ".join([*extra_parts, raw_location]) if extra_parts else raw_location
    else:
        location = " - ".join(loc_parts) if loc_parts else None
    door_uid = build_composite_door_uid(door_id, block=block, building=building, floor=floor, location=location)

    raw_findings = _first(
        record, "findings", "observation", "observations", "recorded_observation",
        "recorded_observations", "defects_remedials", "defects_and_remedials",
        "defect_remedial", "defect", "surveyor_notes", "inspector_notes", "site_notes", "notes",
    )
    findings = _clean_text(raw_findings)
    surveyor_notes_raw = _first(record, "surveyor_notes", "inspector_notes", "site_notes", "notes")
    surveyor_notes = _clean_text(surveyor_notes_raw) if surveyor_notes_raw is not None else ""
    door_type_raw = _first(record, "door_type", "door_type_marking", "leaf_type", "doorset_type")
    door_type = _clean_text(door_type_raw) if door_type_raw is not None else None
    leaf_count_raw = _first(record, "leaf_count", "leaves")
    try:
        lc_str = str(leaf_count_raw).strip() if leaf_count_raw is not None else ""
        if lc_str and re.fullmatch(r"\d+(?:\.0+)?", lc_str):
            leaf_count = int(float(lc_str))
            if not (1 <= leaf_count <= 4):
                leaf_count = None
        else:
            leaf_count = None
    except (TypeError, ValueError):
        leaf_count = None
    if leaf_count is None:
        leaf_count = _derive_leaf_count(door_type, location, surveyor_notes)

    raw_status_input = _first(record, "status", "door_status", "inspection_status", "survey_status", "outcome", "result")
    raw_status = _status(raw_status_input)
    review_reasons_local: list[str] = []
    if raw_status == "unknown":
        if not allow_unknown_status:
            raise ValueError(f"Unsupported or missing inspection status for door {door_id}; manual review required.")
        review_reasons_local.append("UNSUPPORTED_STATUS")
    status = raw_status
    original_status = raw_status if raw_status != "unknown" else (str(raw_status_input or "").strip() or "unknown")

    proposed_raw = _first(
        record, "proposed_action", "required_works", "required_action", "remedial_action",
        "recommended_action", "defects_remedials", "defects_and_remedials", "defect_remedial",
        "surveyor_notes", "inspector_notes", "site_notes",
    )
    proposed_action = _clean_text(proposed_raw)
    pass_contradiction = raw_status == "pass" and has_pass_status_defect_contradiction(
        findings, proposed_action,
        record.get("notes"), record.get("surveyor_notes"), record.get("inspector_notes"), record.get("site_notes"),
    )
    if pass_contradiction:
        status = "fail"
        review_reasons_local.append("PASS_STATUS_DEFECT_CONTRADICTION")
    required = proposed_action
    hold_text = f"{findings} {required}".lower()
    if status != "unknown" and re.search(r"(?<!no\s)(?<!without\s)\b(asbestos|acm|aib|suspect material|quarantine|do not disturb)\b", hold_text):
        status = "excluded"
    priority = _first(record, "priority_text", "priority")
    time_value = _first(record, "est_time_minutes", "labour_minutes", "estimated_minutes")
    try:
        t_str = str(time_value).strip() if time_value is not None else ""
        if t_str and re.fullmatch(r"\d+", t_str):
            minutes = int(t_str)
            if minutes < 0 or minutes > 10080:
                minutes = None
        else:
            minutes = None
    except (TypeError, ValueError):
        minutes = None
    materials = _split_action_items(proposed_action) if (status == "fail" and proposed_action) else []
    if any(m.get("multi_product_ambiguous") for m in materials):
        review_reasons_local.append("MULTI_PRODUCT_ACTION_AMBIGUOUS")
    qty_col_raw = _first(record, "qty", "quantity")
    if qty_col_raw is not None and str(qty_col_raw).strip() != "":
        parsed_col_qty = _parse_strict_qty_cell(qty_col_raw)
        if parsed_col_qty is None:
            review_reasons_local.append("INVALID_QTY_COLUMN")
        elif any(m.get("multi_product_ambiguous") for m in materials):
            # P4-08: Never attach a single dedicated Qty column value to an unsplit multi-product clause.
            review_reasons_local.append("DEDICATED_QTY_COLUMN_UNRECONCILED")
        elif len(materials) == 1 and materials[0].get("qty") is None:
            materials[0]["qty"] = parsed_col_qty
        elif len(materials) > 1:
            review_reasons_local.append("DEDICATED_QTY_COLUMN_UNRECONCILED")

    rating_raw = (
        _first(record, "rating", "fire_rating", "doorset_rating")
        if any(key in record for key in ("rating", "fire_rating", "doorset_rating"))
        else (
            _first(record, "door_type")
            if re.fullmatch(r"(?:FD(?:20|30|60|90|120)S?|EI(?:30|60|90|120)S?)", str(_first(record, "door_type") or "").strip(), re.I)
            else None
        )
    )
    rating, rating_kind = classify_fire_rating(rating_raw)
    if rating_kind == "non_fire":
        review_reasons_local.append("NON_FIRE_RATING_CLASSIFICATION")
    elif rating_kind == "not_applicable":
        review_reasons_local.append("NOT_APPLICABLE_FIRE_RATING")
    elif rating_kind == "minute_only":
        review_reasons_local.append("AMBIGUOUS_MINUTE_RATING")
    elif rating_kind == "unrecognized":
        review_reasons_local.append("UNRECOGNIZED_FIRE_RATING")

    # P4-09: Preserve size_recorded (leaf/frame dimensions) without dropping or overwriting it.
    size_raw = _first(record, "size_recorded", "door_size", "leaf_size", "dimensions", "door_dimensions", "leaf_dimensions")
    size_recorded = _clean_text(size_raw) if size_raw is not None and str(size_raw).strip() else None

    # P3-01: Extract standalone numeric gap measurements & validate against smoke vs non-smoke tolerances.
    gap_measurements: dict[str, float] = {}
    for gk in _GAP_FIELD_KEYS:
        gv = record.get(gk)
        if gv is None or str(gv).strip() == "":
            continue
        parsed_mm = _parse_gap_mm(gv)
        if parsed_mm is not None:
            gap_measurements[gk] = parsed_mm
    is_smoke = bool(rating and rating.upper().endswith("S"))
    gap_breaches = validate_gap_measurements(gap_measurements, is_smoke_door=is_smoke) if gap_measurements else []
    if gap_breaches and raw_status == "pass":
        pass_contradiction = True
        status = "fail"
        if "PASS_STATUS_DEFECT_CONTRADICTION" not in review_reasons_local:
            review_reasons_local.append("PASS_STATUS_DEFECT_CONTRADICTION")

    door_out: dict[str, Any] = {
        "door_id": door_id,
        "door_uid": door_uid,
        "building": building,
        "block": block,
        "floor": floor or location or None,
        "room": room,
        "location": location or None,
        "door_type": door_type or None,
        "size_recorded": size_recorded,
        "leaf_count": leaf_count,
        "rating": rating,
        "rating_classification": rating_kind,
        "status": status,
        "original_status": original_status,
        "findings": findings,
        "finding_verbatim": findings,
        "proposed_action": proposed_action or None,
        "actions_verbatim": required or ("No remedial scope recorded" if status in {"pass", "no_access", "not_inspected", "excluded"} else "Indicative action — specification not supplied"),
        "surveyor_notes": surveyor_notes or None,
        "pass_defect_contradiction": pass_contradiction,
        "gap_measurements": gap_measurements,
        "gap_breaches": gap_breaches,
        "_review_reason": review_reasons_local[0] if review_reasons_local else None,
        "_review_reasons_list": review_reasons_local,
        "required_works": required or ("No remedial scope recorded" if status in {"pass", "no_access", "not_inspected", "excluded"} else "Indicative action — specification not supplied"),
        "priority_text": str(priority).strip() if priority is not None and str(priority).strip() else None,
        "est_time_minutes": minutes,
        "client_supplied": False,
        "materials": materials,
        "page": page or 1,
    }
    if source_tab:
        door_out["source_tab"] = source_tab
    if row_index is not None:
        door_out["row_index"] = row_index
    return door_out


_DOOR_HEADERS = {"door_id", "door_ref", "door_reference", "door_no", "door_number", "id"}
_STATUS_HEADERS = {"status", "inspection_status", "survey_status", "outcome", "result"}
_TEXT_FIELD_KEYS = {
    "findings", "observation", "observations", "recorded_observation", "recorded_observations",
    "required_works", "required_action", "remedial_action", "recommended_action", "proposed_action",
    "defects_remedials", "defects_and_remedials", "defect_remedial",
    "surveyor_notes", "inspector_notes", "site_notes", "notes", "defect",
}


def _header_kind(value: Any) -> str:
    aliases = {
        "door_id": "door_id", "door_ref": "door_ref", "door_reference": "door_reference",
        "door_no": "door_no", "door_number": "door_number", "door": "door_id",
        "asset_id": "door_id", "ref": "door_ref", "id": "door_id",
        "status": "status", "inspection_status": "inspection_status",
        "survey_status": "survey_status", "outcome": "outcome", "result": "result",
        "compliance_status": "status", "overall_status": "status",
        "required_action": "required_action", "required_actions": "required_action",
        "required_works": "required_works",
        "remedial_action": "remedial_action", "remedial_actions": "remedial_action",
        "remedial_works": "required_works", "remedials": "remedial_action",
        "recommended_action": "recommended_action", "recommended_actions": "recommended_action",
        "proposed_action": "proposed_action", "proposed_actions": "proposed_action",
        "action": "proposed_action", "actions": "proposed_action",
        "building": "building", "bldg": "building", "tower": "building",
        "block": "block", "wing": "block", "zone": "block", "core": "block",
        "location": "location", "floor": "floor", "level": "floor", "block_floor": "floor",
        "room": "room", "room_name": "room", "area": "room",
        "rating": "rating", "fire_rating": "fire_rating", "doorset_rating": "doorset_rating",
        "findings": "findings", "observation": "observation", "observations": "observations",
        "defect": "defect", "defects": "defect",
        "notes": "notes", "comments": "notes", "status_notes": "notes",
        "surveyor_notes": "surveyor_notes", "inspector_notes": "inspector_notes", "site_notes": "site_notes",
        "defects_remedials": "defects_remedials", "defects_and_remedials": "defects_and_remedials",
        "defect_remedial": "defect_remedial",
        "priority": "priority", "priority_text": "priority_text",
        "est_time_minutes": "est_time_minutes", "labour_minutes": "labour_minutes",
        "quantity": "quantity", "qty": "qty",
        "level_location": "location", "floor_location": "location", "floor_room": "location",
        "observation_finding": "observation", "proposed_contractor_action": "proposed_action",
        "door_type_marking": "door_type", "door_type": "door_type", "leaf_type": "door_type",
        "doorset_type": "door_type", "leaf_count": "leaf_count", "leaves": "leaf_count",
        # P4-09: Keep door/leaf dimensions distinct from fire_rating and location.
        "size_as_recorded": "size_recorded", "size_recorded": "size_recorded",
        "door_size": "size_recorded", "leaf_size": "size_recorded",
        "dimensions": "size_recorded", "door_dimensions": "size_recorded",
        "leaf_dimensions": "size_recorded", "size": "size_recorded",
        # P3-01: Standalone numeric gap measurement columns.
        "head_gap": "head_gap", "head_gap_mm": "head_gap",
        "top_gap": "top_gap", "top_gap_mm": "top_gap",
        "lock_gap": "lock_gap", "lock_gap_mm": "lock_gap", "lock_side_gap": "lock_gap", "lock_side_gap_mm": "lock_gap",
        "latch_gap": "latch_gap", "latch_gap_mm": "latch_gap", "latch_side_gap": "latch_gap", "latch_side_gap_mm": "latch_gap",
        "meeting_stile_gap": "meeting_stile_gap", "meeting_stile_gap_mm": "meeting_stile_gap", "meeting_gap": "meeting_stile_gap", "meeting_gap_mm": "meeting_stile_gap",
        "hinge_gap": "hinge_gap", "hinge_gap_mm": "hinge_gap", "hinge_side_gap": "hinge_gap", "hinge_side_gap_mm": "hinge_gap",
        "side_gap": "side_gap", "side_gap_mm": "side_gap",
        "perimeter_gap": "perimeter_gap", "perimeter_gap_mm": "perimeter_gap",
        "threshold_gap": "threshold_gap", "threshold_gap_mm": "threshold_gap",
        "bottom_gap": "bottom_gap", "bottom_gap_mm": "bottom_gap",
        "undercut": "undercut_gap", "undercut_mm": "undercut_gap", "undercut_gap": "undercut_gap", "undercut_gap_mm": "undercut_gap",
    }
    key = _norm_header(value)
    if key in aliases:
        return aliases[key]
    collapsed = _norm_header_collapsed(value)
    if collapsed in aliases:
        return aliases[collapsed]
    return key


def _is_schedule_header(cells: list[Any]) -> bool:
    keys = {_header_kind(cell) for cell in cells if cell is not None and str(cell).strip()}
    return bool(keys & _DOOR_HEADERS) and bool(keys & _STATUS_HEADERS)


def _check_header_anomalies(
    raw_header: list[Any],
    keys: list[str],
    source_label: str,
    *,
    data_rows: list[list[Any]] | None = None,
    advisory_warnings: list[str] | None = None,
) -> list[str]:
    anomalies: list[str] = []
    seen: dict[str, int] = {}
    norm_headers = [_norm_header(h) for h in raw_header]
    if "status" in norm_headers and "status_notes" in norm_headers:
        anomalies.append(f"DUPLICATE_HEADER_CONFLICT: {source_label} contains both 'Status' and 'Status Notes' columns — QS review required.")
    for idx, k in enumerate(keys):
        if not k:
            continue
        if k in seen:
            prev_idx = seen[k]
            # P3-02 2-tier safety net: if the duplicate column is completely empty, log as advisory instead of HARD HOLD.
            if data_rows is not None:
                dup_populated = any(
                    idx < len(r) and r[idx] is not None and str(r[idx]).strip() != ""
                    for r in data_rows
                )
                prev_populated = any(
                    prev_idx < len(r) and r[prev_idx] is not None and str(r[prev_idx]).strip() != ""
                    for r in data_rows
                )
                if not dup_populated or not prev_populated:
                    if advisory_warnings is not None:
                        advisory_warnings.append(
                            f"EMPTY_DUPLICATE_HEADER: {source_label} has an empty duplicate column mapping to '{k}' (col {idx + 1})."
                        )
                    continue
            anomalies.append(
                f"HEADER_COLLISION_AMBIGUITY / DUPLICATE_HEADER_CONFLICT: {source_label} has competing populated columns mapping to '{k}' (cols {prev_idx + 1} and {idx + 1})."
            )
        else:
            seen[k] = idx
    return anomalies


def _door_ids_in_cell(value: Any) -> list[str]:
    """Return only complete, allowed Door IDs from a possibly stacked cell."""
    found = []
    for line in str(value or "").splitlines():
        candidate = line.strip().strip("|")
        if _is_door_id(candidate) and candidate not in found:
            found.append(candidate)
    return found


def _within_one_edit(left: str, right: str) -> bool:
    if abs(len(left) - len(right)) > 1:
        return False
    if left == right:
        return True
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) <= 1
    short, long = (left, right) if len(left) < len(right) else (right, left)
    index = edits = 0
    for char in long:
        if index < len(short) and short[index] == char:
            index += 1
        else:
            edits += 1
            if edits > 1:
                return False
    return True


def _within_two_edits(left: str, right: str) -> bool:
    if abs(len(left) - len(right)) > 2:
        return False
    previous = list(range(len(right) + 1))
    for row_index, left_char in enumerate(left, 1):
        current = [row_index]
        for col_index, right_char in enumerate(right, 1):
            current.append(min(
                current[-1] + 1,
                previous[col_index] + 1,
                previous[col_index - 1] + (left_char != right_char),
            ))
        if min(current) > 2:
            return False
        previous = current
    return previous[-1] <= 2


def _status_tokens_in_cell(value: Any) -> list[str]:
    """Extract canonical status tokens safely without substring false-matches.

    Explicitly maps negated tokens ('NON-COMPLIANT', 'NOT PASSED', 'UNPASSED') to fail,
    never 'pass'. One-edit watermark tolerance applies ONLY to long tokens (>= 7 chars)
    and never to short words like PASS/FAIL/HOLD (preventing THRESHOLD/HOLD-OPEN/BYPASS errors).
    """
    negated = {
        "NONCOMPLIANT": "non-compliant",
        "NOTCOMPLIANT": "non-compliant",
        "NOTPASSED": "not passed",
        "UNPASSED": "unpassed",
    }
    exact_known = {
        "NOTINSPECTED": "not inspected",
        "NOACCESS": "no access",
        "PASSED": "passed",
        "PASS": "pass",
        "FAILED": "failed",
        "FAIL": "fail",
        "COMPLIANT": "compliant",
        "DEFECT": "defect",
        "EXCLUDED": "excluded",
        "ONHOLD": "on hold",
        "HOLD": "hold",
        "QUARANTINED": "quarantined",
    }
    fuzzy_known = {k: v for k, v in (negated | exact_known).items() if len(k) >= 7}
    all_known = negated | exact_known
    found: list[str] = []
    pending = ""
    for line in str(value or "").splitlines():
        cleaned_line = _strip_watermark(line)
        compact = re.sub(r"[^A-Z]", "", cleaned_line.upper())
        if not compact:
            continue
        # 1. Exact full-line match (negated checked first automatically via exact key equality)
        if compact in negated:
            found.append(negated[compact])
            pending = ""
            continue
        if compact in exact_known:
            found.append(exact_known[compact])
            pending = ""
            continue
        # 2. Check combined pending wrapped fragments (e.g. "NO A\nCCES\nS" -> "NOACCESS")
        candidate = pending + compact
        if candidate in all_known:
            found.append(all_known[candidate])
            pending = ""
            continue
        # 3. Single-edit watermark tolerance ONLY for long canonical tokens (>= 7 chars)
        near_compact = [label for token, label in fuzzy_known.items() if _within_one_edit(compact, token)]
        if len(near_compact) == 1:
            found.append(near_compact[0])
            pending = ""
            continue
        near_cand = [label for token, label in fuzzy_known.items() if _within_one_edit(candidate, token)]
        if len(near_cand) == 1 and pending:
            found.append(near_cand[0])
            pending = ""
            continue
        if any(
            token.startswith(candidate) or (len(candidate) >= 4 and _within_two_edits(candidate, token))
            for token in fuzzy_known
        ):
            pending = candidate
        else:
            pending = ""
    return found


def _normalise_pdf_cell(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(chr(0xF0B7), "•").replace(chr(0xF0A7), "•")
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    text = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "-", text)
    text = re.sub(r"(?<=[A-Za-z]{7})\n(?=[a-z]{1,3}\b)", "", text)
    text = re.sub(r"\n+", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _color_is_white(color: Any) -> bool:
    if color is None:
        return False
    try:
        if isinstance(color, (int, float)):
            return float(color) >= 0.95
        if isinstance(color, (tuple, list)):
            nums = [float(x) for x in color]
            if len(nums) == 1:
                return nums[0] >= 0.95
            if len(nums) == 3:
                return all(v >= 0.95 for v in nums)
            if len(nums) == 4:
                return all(v <= 0.05 for v in nums)
    except (TypeError, ValueError):
        return False
    return False


def _color_is_dark(color: Any) -> bool:
    if color is None:
        return False
    try:
        if isinstance(color, (int, float)):
            return float(color) <= 0.70
        if isinstance(color, (tuple, list)):
            nums = [float(x) for x in color]
            if len(nums) == 1:
                return nums[0] <= 0.70
            if len(nums) == 3:
                return (0.299 * nums[0] + 0.587 * nums[1] + 0.114 * nums[2]) <= 0.75
            if len(nums) == 4:
                # CMYK: dark if black channel >= 0.25 or total ink >= 0.35
                return nums[3] >= 0.25 or sum(nums[:3]) >= 0.35
    except (TypeError, ValueError):
        return False
    return False


def _dark_background_boxes(page) -> list[tuple[float, float, float, float]]:
    boxes = []
    for rect in (getattr(page, "rects", None) or []):
        if rect.get("fill") is False:
            continue
        if _color_is_dark(rect.get("non_stroking_color")):
            boxes.append((float(rect["x0"]), float(rect["top"]), float(rect["x1"]), float(rect["bottom"])))
    return boxes


def _char_over_dark_bg(char: dict[str, Any], dark_boxes: list[tuple[float, float, float, float]]) -> bool:
    cx = (float(char.get("x0", 0)) + float(char.get("x1", 0))) / 2.0
    cy = (float(char.get("top", 0)) + float(char.get("bottom", 0))) / 2.0
    for x0, top, x1, bottom in dark_boxes:
        if (x0 - 1.0) <= cx <= (x1 + 1.0) and (top - 1.0) <= cy <= (bottom + 1.0):
            return True
    return False


def _is_hidden_pdf_char(obj: dict[str, Any], dark_boxes: list[tuple[float, float, float, float]] | None = None) -> bool:
    """Return True for invisible render modes, <3pt text, or white glyphs not over dark fills."""
    if obj.get("object_type") != "char":
        return False
    size = obj.get("size")
    try:
        if size is not None and float(size) < 3.0:
            return True
    except (TypeError, ValueError):
        pass
    if obj.get("render_mode") in (3, "3"):
        return True
    if _color_is_white(obj.get("non_stroking_color")):
        if dark_boxes and _char_over_dark_bg(obj, dark_boxes):
            return False
        return True
    return False


def _filter_visible_page(page, page_no: int) -> tuple[Any | None, list[str], list[str]]:
    """Strip hidden white-on-white / <3pt text BEFORE pdfplumber extracts text or tables.

    Fail closed: if filtering raises, return None so untrusted hidden text is never extracted.
    """
    dark_boxes = _dark_background_boxes(page)
    hidden_chars = [c for c in (getattr(page, "chars", None) or []) if _is_hidden_pdf_char(c, dark_boxes)]
    flags: list[str] = []
    reasons: list[str] = []
    if hidden_chars:
        hidden_text = "".join(str(c.get("text") or "") for c in hidden_chars).strip()
        if hidden_text:
            flags.append(f"HIDDEN_TEXT_STRIPPED:p{page_no}")
            if _INJECTION_RE.search(hidden_text):
                flags.append(f"PROMPT_INJECTION_SUSPECTED:p{page_no}")
                reasons.append(f"SECURITY_ALERT: Hidden/tiny text matching prompt-injection pattern stripped on page {page_no}.")
            elif len(hidden_text) >= 15:
                reasons.append(f"SECURITY_NOTICE: Hidden/white or <3pt text ({len(hidden_text)} chars) stripped on page {page_no}.")
        try:
            page = page.filter(lambda obj: not _is_hidden_pdf_char(obj, dark_boxes))
        except Exception:
            flags.append(f"HIDDEN_TEXT_FILTER_FAILED:p{page_no}")
            reasons.append(f"SECURITY_ALERT: Hidden text filter failed on page {page_no}; page excluded pending manual review.")
            return None, flags, reasons
    return page, flags, reasons


def _inspect_pdf_security(data: bytes) -> tuple[list[str], list[str]]:
    """Detect encryption, /XFA dynamic forms, /AcroForm, and /Annots via pypdf."""
    flags: list[str] = []
    reasons: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("PDFValidationError: Encrypted/password-protected PDFs are not supported.")
        root = reader.trailer.get("/Root") if reader.trailer else None
        if root is not None:
            root_obj = root.get_object() if hasattr(root, "get_object") else root
            acro = root_obj.get("/AcroForm") if hasattr(root, "get") else None
            if acro is not None:
                acro_obj = acro.get_object() if hasattr(acro, "get_object") else acro
                if hasattr(acro_obj, "get") and acro_obj.get("/XFA") is not None:
                    flags.append("PDF_XFA_DETECTED")
                    reasons.append("Dynamic XFA PDF form detected; manual review required to confirm all fields.")
                else:
                    flags.append("PDF_ACROFORM_DETECTED")
                    reasons.append("PDF AcroForm detected; manual review required to confirm form field overrides.")
        annot_pages = []
        for idx, p in enumerate(reader.pages, 1):
            if p.get("/Annots"):
                annot_pages.append(idx)
        if annot_pages:
            flags.append(f"PDF_ANNOTATIONS:{len(annot_pages)}_pages")
    except ValueError:
        raise
    except Exception:
        flags.append("PDF_SECURITY_PREFLIGHT_PARTIAL")
        reasons.append("PDF_SECURITY_PREFLIGHT_PARTIAL: security inspection incomplete; manual review required.")
    return flags, reasons


def _append_door_reasons(reasons: list[str], parsed_door: dict[str, Any], label: str = "") -> None:
    prefix = f"Door {parsed_door['door_id']}{f' ({label})' if label else ''}: "
    for r in (parsed_door.get("_review_reasons_list") or ([parsed_door["_review_reason"]] if parsed_door.get("_review_reason") else [])):
        if r == "PASS_STATUS_DEFECT_CONTRADICTION":
            reasons.append(f"{prefix}PASS_STATUS_DEFECT_CONTRADICTION — substantive defect/notes text on PASS door; manual review required.")
        elif r == "UNSUPPORTED_STATUS":
            reasons.append(f"{prefix}UNSUPPORTED_STATUS — inspection status '{parsed_door.get('original_status')}' not recognised; manual review required.")
        elif r == "INVALID_QTY_COLUMN":
            reasons.append(f"{prefix}INVALID_QTY_COLUMN — dedicated Qty column value is invalid or non-integer; manual review required.")
        elif r == "DEDICATED_QTY_COLUMN_UNRECONCILED":
            reasons.append(f"{prefix}DEDICATED_QTY_COLUMN_UNRECONCILED — dedicated Qty column conflicts with multi-item action; manual review required.")
        else:
            reasons.append(f"{prefix}{r} — manual review required.")


def _table_records(
    table: list[list[Any]],
    inherited_keys: list[str] | None = None,
    *,
    source_label: str = "schedule",
    extra_reasons: list[str] | None = None,
    advisory_warnings: list[str] | None = None,
    raw_headers_out: list[Any] | None = None,
) -> list[dict[str, Any]] | None:
    if not table:
        return None
    keys = None
    start_index = 0
    for header_index, header in enumerate(table[:_HEADER_SCAN_ROWS]):
        if _is_schedule_header(header):
            keys = [_header_kind(cell) for cell in header]
            if extra_reasons is not None:
                extra_reasons.extend(
                    _check_header_anomalies(
                        header,
                        keys,
                        source_label,
                        data_rows=table[header_index + 1:],
                        advisory_warnings=advisory_warnings,
                    )
                )
            if raw_headers_out is not None:
                raw_headers_out.extend(header)
            start_index = header_index + 1
            break
    if keys is None and inherited_keys and table and len(table[0]) >= len(inherited_keys):
        keys = inherited_keys
    if keys is None:
        return None

    records: list[dict[str, Any]] = []
    for offset, values in enumerate(table[start_index:]):
        if not values or not any(v is not None and str(v).strip() for v in values):
            continue
        # Detect non-empty values under blank header columns or ragged extra columns
        if extra_reasons is not None:
            if any(
                (i >= len(keys) or not keys[i]) and values[i] is not None and str(values[i]).strip()
                for i in range(len(values))
            ):
                extra_reasons.append(
                    f"RAGGED_OR_BLANK_HEADER_DATA: {source_label} row {start_index + offset + 1} has non-empty data outside mapped headers."
                )

        # Preserve FIRST mapped column on duplicate header collision (never last-column-wins!)
        raw_row: dict[str, Any] = {}
        row: dict[str, Any] = {}
        for i in range(min(len(keys), len(values))):
            k = keys[i]
            if not k or k in row:
                continue
            raw_val = values[i]
            raw_row[k] = raw_val
            row[k] = _normalise_pdf_cell(raw_val) if k in _TEXT_FIELD_KEYS else raw_val

        # Skip repeated header rows inside stitched tables
        if _is_schedule_header(values):
            continue

        id_key = next((key for key in ("door_id", "door_ref", "door_reference", "door_no", "door_number") if row.get(key) is not None and str(row.get(key)).strip()), None)
        if not id_key:
            # Skip obvious summary/total lines only if they contain no status token
            row_joined = " ".join(str(v or "") for v in values).strip()
            if re.match(r"(?i)^(?:total|sub[- ]?total|summary|grand total|notes?:)\b", row_joined):
                continue
            records.append({
                "__parser_review_reason__": f"UNPARSEABLE_DOOR_ROW: {source_label} row {start_index + offset + 1} is missing a Door ID."
            })
            continue

        raw_id_cell = str(raw_row[id_key] or "")
        door_ids = _door_ids_in_cell(raw_id_cell)
        if not door_ids:
            id_text = _clean_text(raw_id_cell)
            if re.match(r"(?i)^(?:total|sub[- ]?total|grand total|n/?a)$", id_text):
                continue
            records.append({
                "__parser_review_reason__": (
                    f"UNPARSEABLE_DOOR_ROW: {source_label} row {start_index + offset + 1} has unsupported Door ID reference."
                )
            })
            continue

        status_key = next((key for key in ("status", "inspection_status", "survey_status", "outcome", "result") if key in row), None)
        raw_status = raw_row.get(status_key) if status_key else None
        status_tokens = _status_tokens_in_cell(raw_status)
        if len(door_ids) > 1:
            if len(status_tokens) != len(door_ids):
                records.append({
                    "__parser_review_reason__": (
                        f"STACKED_ROW_ALIGNMENT_UNSAFE: {len(door_ids)} Door IDs but "
                        f"{len(status_tokens)} recognised status values; row was not expanded."
                    )
                })
                continue
            for index, door_id in enumerate(door_ids):
                expanded = dict(row)
                expanded[id_key] = door_id
                if status_key:
                    expanded[status_key] = status_tokens[index]
                # Pair per-line values cleanly when line counts align with stacked Door IDs
                for k in raw_row:
                    if k in {id_key, status_key}:
                        continue
                    cell_lines = [ln.strip() for ln in str(raw_row[k] or "").splitlines() if ln.strip()]
                    if len(cell_lines) == len(door_ids):
                        expanded[k] = _normalise_pdf_cell(cell_lines[index]) if k in _TEXT_FIELD_KEYS else cell_lines[index]
                expanded["__row_index__"] = start_index + offset + 1
                records.append(expanded)
        else:
            if status_key:
                if len(status_tokens) == 1:
                    row[status_key] = status_tokens[0]
                elif len(status_tokens) == 0:
                    # Keep original string (so unknown status like 'Red'/'Amber'/'C1' is visible in diagnostics)
                    row[status_key] = _strip_watermark(raw_status).strip()
            row["__row_index__"] = start_index + offset + 1
            records.append(row)
    return records


_PIPE_CARD_HEADER_RE = re.compile(
    rf"^\s*(?:DOOR|REF|ASSET)\s+((?:{_DOOR_ID_BASE}|\d{{1,5}}[A-Z]?){_BLOCK_QUAL_RE}?)\s*\|\s*(.+?)\s*$",
    re.I,
)
_PIPE_CARD_TAIL_STATUS_RE = re.compile(
    r"\s+(NOT\s+INSPECTED|NO\s+ACCESS|NON[- ]?COMPLIANT|NOT\s+COMPLIANT|NOT\s+PASSED|UNPASSED|"
    r"QUARANTINED|EXCLUDED|ON\s+HOLD|PASSED|PASS|FAILED|FAIL|COMPLIANT|DEFECT)\s*$",
    re.I,
)
_PIPE_CARD_TAIL_RATING_RE = re.compile(
    r"\s+((?:FD|EI)\s*(?:20|30|45|60|90|120|240)S?)(?:\s+(Double\s+Leaf(?:\s*/\s*Pair)?|Single\s+Leaf|Pair))?\s*$",
    re.I,
)
_PIPE_CARD_FOOTER_RE = re.compile(
    r"(?i)(?:confidential\s+qa\s+test\s+survey|page\s+\d+\s*$|^IMG_\d+\.(?:jpg|jpeg|png)\b)"
)


def _parse_single_pipe_card(header_id: str, header_rest: str, body_lines: list[str], page_no: int, row_index: int) -> dict[str, Any] | None:
    if not _is_door_id(header_id, allow_numeric=True):
        return None
    rest = header_rest.strip()
    m_status = _PIPE_CARD_TAIL_STATUS_RE.search(rest)
    if not m_status:
        return None
    status_raw = m_status.group(1).strip()
    rest = rest[:m_status.start()].strip()

    rating_raw = ""
    door_type_hdr = ""
    m_rating = _PIPE_CARD_TAIL_RATING_RE.search(rest)
    if m_rating:
        rating_raw = m_rating.group(1).strip()
        door_type_hdr = (m_rating.group(2) or "").strip()
        location_hdr = rest[:m_rating.start()].strip(" |-")
    else:
        location_hdr = rest.strip(" |-")

    block_floor = ""
    config_text = door_type_hdr
    findings_lines: list[str] = []
    remedial_lines: list[str] = []
    notes_lines: list[str] = []
    section = "meta"

    for raw_line in body_lines:
        line = re.sub(r"\(cid:127\)", "•", raw_line).strip()
        if not line:
            continue
        if _PIPE_CARD_FOOTER_RE.search(line):
            continue
        if re.match(r"(?i)^IMG_\d+\.(?:jpg|jpeg|png)\b", line):
            continue
        if re.match(r"(?i)^inspection\s+criterion\b", line):
            section = "findings"
            continue
        if re.match(r"(?i)^specified\s+remedial\s+works\b", line):
            section = "remedial"
            continue
        if re.match(r"(?i)^inspector\s+notes\s*:", line):
            section = "notes"
            note_val = re.sub(r"(?i)^inspector\s+notes\s*:\s*", "", line).strip()
            if note_val:
                notes_lines.append(note_val)
            continue
        if re.match(r"(?i)^access\s*&\s*logistics\s*:", line):
            section = "notes"
            acc_val = re.sub(r"(?i)^access\s*&\s*logistics\s*:\s*", "", line).strip()
            if acc_val:
                notes_lines.append(f"Access: {acc_val}")
            continue
        if section == "meta":
            m_bf = re.search(r"(?i)block\s*/\s*floor\s*:\s*(.+?)(?=\s+asset\s+qr\s*:|\s+configuration\s*:|$)", line)
            if m_bf and not block_floor:
                block_floor = m_bf.group(1).strip()
            m_cfg = re.search(r"(?i)configuration\s*:\s*(.+?)\s*$", line)
            if m_cfg:
                config_text = m_cfg.group(1).strip()
            continue
        if section == "findings":
            findings_lines.append(line)
        elif section == "remedial":
            if line.startswith("•"):
                remedial_lines.append(line.lstrip("•").strip())
            elif remedial_lines:
                remedial_lines[-1] = f"{remedial_lines[-1]} {line}".strip()
            else:
                remedial_lines.append(line)
        elif section == "notes":
            if notes_lines and re.match(r"(?i)^(?:full\s+leaf\s+elevation|head\s*&\s*lock\s+gap|\d+(?:\.\d+)?mm\s+)", line):
                section = "after"
                continue
            notes_lines.append(line)

    full_location = f"{block_floor} — {location_hdr}".strip(" —") if block_floor and location_hdr and block_floor.lower() not in location_hdr.lower() else (location_hdr or block_floor)
    status_norm = _status(status_raw)
    if status_norm == "pass":
        findings_text = "Door assembly compliant with inspection criteria." if not any("gap" in x.lower() for x in findings_lines) else "; ".join(findings_lines)
        action_text = "; ".join(remedial_lines) if remedial_lines else "No remedial works required"
    else:
        findings_text = "; ".join(findings_lines) if findings_lines else "See door inspection card"
        action_text = "; ".join(remedial_lines) if remedial_lines else ""

    leaf_count = 2 if re.search(r"(?i)\b(?:double|pair)\b", config_text) else (1 if re.search(r"(?i)\bsingle\b", config_text) else None)
    kv: dict[str, Any] = {
        "door_id": header_id.strip().upper(),
        "location": full_location or None,
        "floor": block_floor or None,
        "rating": rating_raw or None,
        "status": status_raw,
        "door_type": config_text or None,
        "leaf_count": leaf_count,
        "findings": findings_text,
        "proposed_action": action_text,
        "surveyor_notes": "; ".join(notes_lines) if notes_lines else None,
    }
    parsed = _door(kv, page_no, allow_unknown_status=True, allow_numeric_id=True, row_index=row_index)
    parsed["_source_kind"] = "card"
    return parsed


def _parse_pipe_card_stream(
    page_texts: list[tuple[int, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse Bolster / RiskBase pipe-delimited door cards across page breaks cleanly."""
    cards: list[dict[str, Any]] = []
    reasons: list[str] = []
    current: dict[str, Any] | None = None

    def flush():
        nonlocal current
        if current is None:
            return
        parsed = _parse_single_pipe_card(
            current["id"], current["rest"], current["lines"], current["page"], len(cards) + 1
        )
        if parsed is not None:
            cards.append(parsed)
        else:
            reasons.append(
                f"UNPARSEABLE_DOOR_ROW: Pipe card '{current['id']}' on page {current['page']} could not be parsed; manual review required."
            )
        current = None

    for page_no, raw_text in page_texts:
        for line in (raw_text or "").splitlines():
            m = _PIPE_CARD_HEADER_RE.match(line)
            if m and _PIPE_CARD_TAIL_STATUS_RE.search(m.group(2)):
                flush()
                current = {"id": m.group(1), "rest": m.group(2), "lines": [], "page": page_no}
                continue
            if current is not None:
                if re.search(r"(?i)bolster\s*/\s*riskbase\s+compliance\s+export\s*\|", line):
                    continue
                if re.search(r"(?i)\|\s*ref:\s*[A-Z0-9-]+\s*$", line):
                    continue
                current["lines"].append(line)
    flush()
    return cards, reasons


def _parse_door_card_blocks(page_text: str, page_no: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse Bolster / BORIS / RiskBase vertical key-value door card blocks fail-closed."""
    records: list[dict[str, Any]] = []
    reasons: list[str] = []
    blocks = re.split(r"(?im)(?=^\s*(?:door\s+(?:id|ref(?:erence)?|no\.?|number))\s*[:=]\s*)", page_text or "")
    for idx, block in enumerate(blocks):
        if not re.match(r"(?i)^\s*door\s+(?:id|ref(?:erence)?|no\.?|number)\s*[:=]", block):
            continue
        kv: dict[str, str] = {}
        for line in block.splitlines():
            m = re.match(r"^\s*([A-Za-z][A-Za-z0-9 /&_-]{1,36})\s*[:=]\s*(.+?)\s*$", line)
            if not m:
                continue
            kind = _header_kind(m.group(1))
            val = m.group(2).strip()
            if kind and val and kind not in kv:
                kv[kind] = val
        id_val = kv.get("door_id") or kv.get("door_ref") or kv.get("door_reference") or kv.get("door_no") or kv.get("door_number")
        if id_val and _is_door_id(id_val, allow_numeric=True):
            parsed = _door(kv, page_no, allow_unknown_status=True, allow_numeric_id=True, row_index=idx + 1)
            records.append(parsed)
        elif id_val:
            reasons.append(f"UNPARSEABLE_DOOR_ROW: Door card on page {page_no} has unsupported Door ID reference.")
    return records, reasons


def _normalise_standard_label(raw: str) -> str:
    """Keep canonical spacing in BS standards (e.g. 'BS 8214:2026', 'BS 8214/BS 9999')."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    text = re.sub(r"(?i)\bBS\s*8214\s*:\s*(20\d{2})\b", r"BS 8214:\1", text)
    text = re.sub(r"(?i)\bBS\s*8214\s*/\s*BS\s*9999\b", "BS 8214/BS 9999", text)
    return text


def _validate_survey_date(date_str: str | None) -> str | None:
    """Flag impossible calendar dates (e.g. 'Feb 30 2026') or ambiguous DD/MM vs MM/DD numeric dates."""
    if not date_str or not str(date_str).strip():
        return None
    import datetime as _dt
    s = str(date_str).strip()
    # Ambiguous slash numeric dates where both parts <= 12 (e.g. 04/05/2026)
    m_slash = re.fullmatch(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", s)
    if m_slash:
        p1, p2, yr = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        if yr < 100:
            yr += 2000
        if p1 > 31 or p2 > 31 or (p1 > 12 and p2 > 12) or p1 == 0 or p2 == 0:
            return f"INVALID_SURVEY_DATE: '{s}' is not a valid calendar date; manual confirmation required."
        if p1 <= 12 and p2 <= 12:
            return f"AMBIGUOUS_SURVEY_DATE_FORMAT: '{s}' could be DD/MM or MM/DD; manual confirmation required."
        day, month = (p1, p2) if p1 > 12 else (p2, p1)
        try:
            _dt.date(yr, month, day)
        except ValueError:
            return f"INVALID_SURVEY_DATE: '{s}' is not a valid calendar date; manual confirmation required."
        return None
    # Dotted YYYY.MM.DD or ISO YYYY-MM-DD
    m_iso = re.fullmatch(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if m_iso:
        try:
            _dt.date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return f"INVALID_SURVEY_DATE: '{s}' is not a valid calendar date; manual confirmation required."
        return None
    # Month-name dates (e.g. "Feb 30 2026", "15 December 2026", "14-May-26")
    for fmt in ("%d %B %Y", "%d %b %Y", "%d-%b-%y", "%d-%b-%Y", "%B %d %Y", "%b %d %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            _dt.datetime.strptime(s, fmt)
            return None
        except ValueError:
            continue
    if re.search(r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", s):
        return f"INVALID_SURVEY_DATE: '{s}' is not a valid calendar date; manual confirmation required."
    return None


def _extract_document_metadata(page_text: str) -> dict[str, Any]:
    """Extract document-first header metadata from both colon-style and table-row texts."""
    meta: dict[str, Any] = {
        "end_client_name": None,
        "contractor_company": None,
        "site_name": None,
        "site_address": None,
        "survey_date": None,
        "survey_standard": None,
        "total_doors_declared": None,
        "jurisdiction": None,
        "job_reference": None,
    }
    if not page_text:
        return meta

    def _clean_meta(value: str) -> str:
        s = re.sub(r"^\s*(?:\[TEST\]\s*)?[-.:–—]*\s*", "", value.strip())
        return re.sub(r"\s+", " ", s).strip(" ·|;,-")

    _next_label = (
        r"(?:\s+(?:Project:|Site(?:\s+(?:Name|Address))?:|Client(?:\s*/\s*(?:End[- ]User|Managing\s+Agent))?:|"
        r"Managing\s+Agent:|Inspecting\s+Contractor:|Contractor:|Job\s+Reference:|Reference\s+Standard:|Standard:|"
        r"Survey\s+date:|Inspection\s+Date:|Jurisdiction:|Total\s+door\s+records:|"
        r"Exported\s+Rows:|Door\s+Schedule|Door\s+ID)|\r?\n|$)"
    )

    _label_line_re = re.compile(
        r"^\s*(?:Project|Site(?:\s+(?:Name|Address))?|Client(?:\s*/\s*(?:End[- ]User|Managing\s+Agent))?|"
        r"Managing\s+Agent|Inspecting\s+Contractor|Contractor|Job\s+Reference|Reference\s+Standard|Standard|"
        r"Survey\s+date|Inspection\s+Date|Jurisdiction|Total\s+door\s+records|Exported\s+Rows|"
        r"Door[- ]by[- ]Door|Door\s+Schedule|Door\s+ID|Page\s+\d+|Status|Fire\s+Rating)\b",
        re.I,
    )

    def _capture_wrapped(match: re.Match, full_text: str) -> str:
        val = _clean_meta(match.group(1))
        rest = full_text[match.end():]
        if rest.startswith(("\n", "\r\n")):
            next_nl = rest.lstrip("\r\n").splitlines()
            if next_nl:
                nxt = next_nl[0].strip()
                if nxt and not _label_line_re.match(nxt) and ":" not in nxt[:28] and len(nxt) <= 90:
                    val = _clean_meta(f"{val} {nxt}")
        return val

    # 1. Colon-style headers (multi-line safe with re.M and wrapped continuation support)
    colon_patterns = {
        "site_name": rf"(?:^|\n)\s*(?:Project|Site\s+Name\s*&\s*Address):\s*([^\r\n]+?)(?={_next_label})",
        "site_address": rf"(?:^|\n)\s*(?:Site\s+Address|Site):\s*([^\r\n]+?)(?=\s*(?:·|\|)|{_next_label})",
        "end_client_name": rf"(?:^|\n)\s*(?:Client\s*/\s*(?:End[- ]User|Managing\s+Agent)|Managing\s+Agent|Client):\s*([^\r\n]+?)(?={_next_label})",
        "contractor_company": rf"(?:^|\n)\s*(?:Inspecting\s+Contractor|Contractor):\s*([^\r\n]+?)(?={_next_label})",
        "survey_date": rf"(?:^|\n)\s*(?:Survey\s+date|Inspection\s+Date):\s*([^\r\n]+?)(?={_next_label})",
        "jurisdiction": rf"(?:^|\n)\s*Jurisdiction:\s*([^\r\n]+?)(?={_next_label})",
        "job_reference": rf"(?:^|\n)\s*Job\s+Reference:\s*([A-Za-z0-9_./-]+)(?={_next_label})",
    }
    for key, pattern in colon_patterns.items():
        match = re.search(pattern, page_text, re.I | re.M)
        if match:
            val = _capture_wrapped(match, page_text) if key in {"site_name", "site_address", "end_client_name", "contractor_company"} else _clean_meta(match.group(1))
            if val:
                meta[key] = val

    # 2. Colon-less table-row metadata (e.g. Oakwood / mobile-app exports)
    table_row_patterns = {
        "end_client_name": r"Client\s*/\s*End[- ]User\s*:?\s+(.+?)(?=\s+(?:Job Reference|Site Address|Inspection Date|Survey Date|Inspecting Contractor|Jurisdiction|Exported Rows|Billable Unit)\b|\r?\n|$)",
        "job_reference": r"Job Reference\s*:?\s+([A-Za-z0-9_./-]+)(?=\s+(?:Site Address|Inspection Date|Inspecting Contractor|Jurisdiction)\b|\r?\n|$)",
        "site_address": r"Site Address\s*:?\s+(.+?)(?=\s+(?:Inspection Date|Survey Date|Inspecting Contractor|Jurisdiction|Exported Rows|Billable Unit)\b|\r?\n|$)",
        "survey_date": r"(?:Inspection Date|Survey Date)\s*:?\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}|\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})",
        "contractor_company": r"Inspecting Contractor\s*:?\s+(.+?)(?=\s+(?:Jurisdiction|Exported Rows|Billable Unit|Door[- ]by[- ]Door|Door ID)\b|\r?\n|$)",
        "jurisdiction": r"Jurisdiction\s*:?\s+([A-Za-z &/-]+?)(?=\s+(?:Exported Rows|Billable Unit|Door[- ]by[- ]Door|Total door records)\b|\r?\n|$)",
    }
    for key, pattern in table_row_patterns.items():
        if not meta.get(key):
            match = re.search(pattern, page_text, re.I | re.M)
            if match:
                val = _clean_meta(match.group(1))
                if val:
                    meta[key] = val

    # Derive clean site_name from site_address if Project: was absent
    if not meta["site_name"] and meta["site_address"]:
        meta["site_name"] = _clean_meta(meta["site_address"])

    # Normalize known UK jurisdiction canonical labels; preserve unknown jurisdictions verbatim (never default silently!)
    if meta["jurisdiction"]:
        j_low = re.sub(r"\s+", " ", meta["jurisdiction"]).casefold()
        if j_low == "scotland":
            meta["jurisdiction"] = "Scotland"
        elif j_low in {"ni", "northern ireland"}:
            meta["jurisdiction"] = "Northern Ireland"
        elif j_low == "wales":
            meta["jurisdiction"] = "Wales"
        elif j_low in {"england", "england & wales", "england and wales"}:
            meta["jurisdiction"] = "England & Wales"

    count_match = re.search(r"(?:Total door records|Exported Rows|TOTAL\s+ESTATE\s+SURVEYED)\s*:?\s*(\d+)\b", page_text, re.I)
    if count_match:
        meta["total_doors_declared"] = int(count_match.group(1))

    std_match = re.search(r"BS\s*8214\s*(?::\s*20\d{2}|/\s*BS\s*9999)", page_text, re.I)
    if std_match:
        meta["survey_standard"] = _normalise_standard_label(std_match.group(0))

    return meta


def _apply_common_meta_and_note_checks(metadata: dict[str, Any], text: str, reasons: list[str], source_label: str) -> None:
    """Apply identical addendum, conflict, date-validity, and jurisdiction checks across all 4 formats."""
    if text:
        if _ADDENDUM_RE.search(text):
            reasons.append(f"Revision addendum detected ({source_label}); manual reconciliation required.")
        if _CONFLICT_NOTES_RE.search(text):
            reasons.append(f"Potential conflicting survey notes detected ({source_label}); manual reconciliation required.")
    date_issue = _validate_survey_date(metadata.get("survey_date"))
    if date_issue:
        reasons.append(date_issue)
    jur = metadata.get("jurisdiction")
    if jur and jur not in {"England & Wales", "Wales", "Scotland", "Northern Ireland"}:
        reasons.append(f"UNRECOGNIZED_JURISDICTION: '{jur}' requires manual confirmation.")


def _decode_xml_for_dtd_scan(data: bytes) -> str:
    """Decode XML bytes across UTF-8 and UTF-16 encodings so DTD/ENTITY scans cannot be bypassed."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="ignore")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="ignore")
    if b"\x00" in data[:256]:
        # Heuristic: UTF-16LE/BE without BOM (e.g. "<\x00!\x00D\x00O\x00C...")
        parts = []
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                parts.append(data.decode(enc, errors="ignore"))
            except Exception:
                pass
        return "\n".join(parts)
    return data.decode("utf-8", errors="ignore")


def _safe_zip_read_all_xml(zf: zipfile.ZipFile, max_total_bytes: int, label: str) -> dict[str, bytes]:
    """Stream-read ZIP entries enforcing real decompressed byte limits, ratio guard, and UTF-8/UTF-16 DTD scan."""
    total = 0
    xml_entries: dict[str, bytes] = {}
    for info in zf.infolist():
        if info.file_size > max_total_bytes:
            raise ValueError(f"{label} exceeds safe uncompressed size limit")
        if info.compress_size > 0 and info.file_size > 1_048_576:
            if (info.file_size / info.compress_size) > _MAX_ZIP_COMPRESSION_RATIO:
                raise ValueError(f"{label} exceeds safe ZIP compression ratio limit (possible zip bomb)")
        member_bytes = 0
        chunks: list[bytes] = []
        with zf.open(info, "r") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                member_bytes += len(chunk)
                total += len(chunk)
                if total > max_total_bytes:
                    raise ValueError(f"{label} exceeds safe uncompressed size limit")
                if info.compress_size > 0 and member_bytes > 1_048_576 and (member_bytes / info.compress_size) > _MAX_ZIP_COMPRESSION_RATIO:
                    raise ValueError(f"{label} exceeds safe ZIP compression ratio limit (possible zip bomb)")
                if info.filename.lower().endswith(".xml"):
                    chunks.append(chunk)
        if info.filename.lower().endswith(".xml"):
            data = b"".join(chunks)
            upper = _decode_xml_for_dtd_scan(data).upper()
            if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                raise ValueError(f"{label} contains forbidden XML DTD/entity declarations")
            xml_entries[info.filename] = data
    return xml_entries


def _empty_metadata() -> dict[str, Any]:
    return {
        "end_client_name": None, "contractor_company": None, "site_name": None,
        "site_address": None, "survey_date": None, "survey_standard": None,
        "total_doors_declared": None, "jurisdiction": None, "job_reference": None,
    }


def _normalise_census_token(raw_token: str) -> str:
    return re.sub(r"\s+", " ", raw_token.strip().upper()).replace(" ( ", " (")


_NON_DOOR_LABEL_BEFORE_RE = re.compile(
    r"(?i)(?:report\s+ref(?:erence)?|asset\s+qr|qr\s*code|scheme\s+ref|cert(?:ification)?\.?|certifire|job\s+ref(?:erence)?|project\s+ref|ref)\s*[:#]?\s*$"
)


def _extract_census_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    source = text or ""
    for match in _CENSUS_DOOR_ID.finditer(source):
        token = _normalise_census_token(match.group(0))
        compact = token.replace(" ", "")
        if _BLOCKED_DOOR_REF.match(compact) or _COMPACT_FIRE_RATING.match(compact) or _NON_DOOR_CENSUS_PREFIX.match(compact):
            continue
        if _CONCAT_DOOR_ID.match(compact):
            continue
        # Skip non-door references preceded on the same line by Report Reference / Asset QR / Scheme Ref / Certifire
        line_start = source.rfind("\n", 0, match.start()) + 1
        prefix_ctx = source[line_start:match.start()]
        if _NON_DOOR_LABEL_BEFORE_RE.search(prefix_ctx):
            continue
        # Skip 3-segment year-bearing prefixes truncated from 4-segment report references (e.g. BLST-TW-2026-1148)
        after_ctx = source[match.end():match.end() + 10]
        if re.search(r"[-_](?:19|20)\d{2}$", token) and re.match(r"^[-_]\d{2,6}\b", after_ctx):
            continue
        tokens.append(token)
    return tokens


_NON_SCHEDULE_SECTION_RE = re.compile(
    r"(?im)^\s*(?:appendix(?:\s+[a-z0-9]+)?|legend|glossary|definitions|key\s+to\s+(?:symbols|abbreviations)|"
    r"summary\s+of\s+findings|terms\s+and\s+conditions|disclaimer|methodology|references|contents)\b"
)


def _derive_coordinate_column_ranges(header_band: list[dict[str, Any]]) -> dict[str, tuple[float, float]] | None:
    """Derive strictly non-overlapping [x0, x1) column ranges from detected header words (P2-10)."""
    ordered = sorted(header_band, key=lambda w: float(w["x0"]))
    anchors: dict[str, float] = {}
    i = 0
    while i < len(ordered):
        txt = str(ordered[i].get("text") or "").strip()
        nxt = str(ordered[i + 1].get("text") or "").strip() if i + 1 < len(ordered) else ""
        two = f"{txt} {nxt}".strip()
        x0 = float(ordered[i]["x0"])
        if re.match(r"(?i)^(?:door\s+(?:id|ref|no|number)|asset\s+id|ref)$", two):
            anchors.setdefault("door_id", x0)
            i += 2
            continue
        if re.match(r"(?i)^(?:door|ref|id)$", txt):
            anchors.setdefault("door_id", x0)
            i += 1
            continue
        if re.match(r"(?i)^(?:fire\s+rating|rating)$", two) or re.match(r"(?i)^rating$", txt):
            anchors.setdefault("rating", x0)
            i += 2 if re.match(r"(?i)^fire\s+rating$", two) else 1
            continue
        if re.match(r"(?i)^(?:inspection\s+status|survey\s+status)$", two) or re.match(r"(?i)^(?:status|outcome|result)$", txt):
            anchors.setdefault("status", x0)
            i += 2 if re.match(r"(?i)^(?:inspection|survey)\s+status$", two) else 1
            continue
        if re.match(r"(?i)^(?:location|floor|level|room)$", txt):
            anchors.setdefault("location", x0)
            i += 1
            continue
        if re.match(r"(?i)^(?:recorded\s+(?:observation|observations|finding|findings)|proposed\s+action|required\s+(?:works|action)|remedial\s+(?:action|works)|defects?\s+(?:and|&|/))", two):
            anchors.setdefault("findings", x0)
            i += 2
            continue
        if re.match(r"(?i)^(?:findings?|defects?|observations?|notes?|remedials?|actions?)$", txt):
            anchors.setdefault("findings", x0)
            i += 1
            continue
        i += 1

    if "door_id" not in anchors or "status" not in anchors:
        return None
    sorted_cols = sorted(anchors.items(), key=lambda kv: kv[1])
    ranges: dict[str, tuple[float, float]] = {}
    for idx, (col_name, start_x) in enumerate(sorted_cols):
        end_x = sorted_cols[idx + 1][1] if idx + 1 < len(sorted_cols) else float("inf")
        if end_x <= start_x:
            return None
        ranges[col_name] = (0.0 if idx == 0 else start_x, end_x)
    return ranges


def _reconcile_card_with_existing_doors(
    doors: list[dict[str, Any]],
    card: dict[str, Any],
    reasons: list[str],
    page_label: str,
) -> None:
    """Reconcile vertical/pipe card against any summary table row sharing the same Door ID (P2-02)."""
    cid = str(card["door_id"]).upper()
    matched = [d for d in doors if str(d["door_id"]).upper() == cid and d.get("door_uid") == card.get("door_uid")]
    if not matched:
        matched = [d for d in doors if str(d["door_id"]).upper() == cid and d.get("page") == card.get("page")]
    if not matched:
        _append_door_reasons(reasons, card, page_label)
        doors.append(card)
        return
    existing = matched[0]
    ex_status = str(existing.get("status") or "").lower()
    card_status = str(card.get("status") or "").lower()
    if ex_status == "pass" and (card_status == "fail" or card.get("pass_defect_contradiction")):
        existing["original_status"] = "pass"
        existing["status"] = "fail"
        existing["pass_defect_contradiction"] = True
        if card.get("findings") and card.get("findings") != existing.get("findings"):
            existing["findings"] = f"{existing.get('findings')}; {card.get('findings')}".strip("; ")
            existing["finding_verbatim"] = existing["findings"]
        if card.get("proposed_action"):
            existing["proposed_action"] = card["proposed_action"]
            existing["required_works"] = card["proposed_action"]
            existing["actions_verbatim"] = card["proposed_action"]
        if card.get("materials"):
            existing["materials"] = card["materials"]
        rl = list(existing.get("_review_reasons_list") or [])
        if "PASS_STATUS_DEFECT_CONTRADICTION" not in rl:
            rl.append("PASS_STATUS_DEFECT_CONTRADICTION")
        existing["_review_reasons_list"] = rl
        existing["_review_reason"] = rl[0]
        reasons.append(f"{page_label} ({cid}): PASS_STATUS_DEFECT_CONTRADICTION — summary row marked PASS while door card records FAIL/defects; manual review required.")
    elif ex_status == "fail" and card_status == "pass":
        existing["pass_defect_contradiction"] = True
        reasons.append(f"{page_label} ({cid}): PASS_STATUS_DEFECT_CONTRADICTION — door card marked PASS while summary row records FAIL; manual review required.")
    else:
        for field in ("floor", "block", "building", "room", "location", "rating", "surveyor_notes"):
            if not existing.get(field) and card.get(field):
                existing[field] = card[field]


def parse_pdf_bytes(data: bytes, page_offset: int = 0) -> dict[str, Any]:
    """Parse digital/mixed schedule PDFs; filter hidden/tiny text and classify pages accurately."""
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("pdfplumber is required for deterministic PDF extraction") from exc
    if not data or not data.startswith(b"%PDF-"):
        raise ValueError("Input is not a PDF")

    security_flags, security_reasons = _inspect_pdf_security(data)

    doors: list[dict[str, Any]] = []
    reasons: list[str] = list(security_reasons)
    scanned_pages = 0
    schedule_marker_pages = 0
    schedule_header_pages = 0
    rejected_schedule_rows = 0
    inherited_schedule_keys: list[str] | None = None
    page_classifications: list[str] = []
    advisory_warnings: list[str] = []
    mixed_page_meta: list[tuple[int, float, int]] = []  # (page_no_abs, max_img_ratio, text_len)
    census_ids: list[str] = []
    metadata: dict[str, Any] = _empty_metadata()
    pipe_card_pages: list[tuple[int, str]] = []

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page_no, raw_page in enumerate(pdf.pages, start=1):
            page, hidden_flags, hidden_reasons = _filter_visible_page(raw_page, page_no)
            security_flags.extend(hidden_flags)
            reasons.extend(hidden_reasons)
            if page is None:
                page_classifications.append("EXCLUDED_SECURITY")
                continue

            page_text = page.extract_text() or ""
            # P2-01: Scope pipe-card detection PER PAGE (never sticky across subsequent table pages!).
            page_has_pipe_card_header = any(
                (m := _PIPE_CARD_HEADER_RE.match(ln)) and _PIPE_CARD_TAIL_STATUS_RE.search(m.group(2))
                for ln in page_text.splitlines()
            )
            # P2-09: Reset inherited_schedule_keys at unrelated section boundaries (appendix, legend, glossary, etc.).
            if page_has_pipe_card_header or _NON_SCHEDULE_SECTION_RE.search(page_text):
                inherited_schedule_keys = None
            if re.search(r"\b(?:door[- ]by[- ]door\s+schedule|door\s+schedule)\b", page_text, re.I):
                schedule_marker_pages += 1
            if _ADDENDUM_RE.search(page_text):
                reasons.append(f"Revision addendum detected on page {page_no}; manual reconciliation required.")
            if _CONFLICT_NOTES_RE.search(page_text):
                reasons.append(f"Potential conflicting survey notes on page {page_no}; manual reconciliation required.")

            try:
                tables = page.extract_tables() or []
            except Exception:
                tables = []
                reasons.append(f"Table extraction uncertain on page {page_no}; manual review required.")

            # P2-04 refinement: Accurate page classification: DIGITAL / MIXED / IMAGE_ONLY.
            # Defer HARD HOLD vs non-blocking EVIDENCE_PHOTOS_PRESENT until after structured doors are extracted.
            page_area = max(float(raw_page.width) * float(raw_page.height), 1.0)
            has_any_image = bool(raw_page.images)
            max_image_ratio = max(
                (
                    (float(img.get("width", 0)) * float(img.get("height", 0))) / page_area
                    for img in (raw_page.images or [])
                ),
                default=0.0,
            )
            large_image = max_image_ratio >= 0.30
            has_door_card_labels = bool(
                re.search(r"(?im)\bdoor\s+(?:id|ref(?:erence)?|no\.?|number)\s*[:=]", page_text)
                and re.search(r"(?im)\b(?:status|outcome|result)\s*[:=]", page_text)
            )
            has_digital_schedule = bool(tables) or has_door_card_labels or page_has_pipe_card_header or len(page_text.strip()) >= 200
            if has_any_image and ((len(page_text.strip()) < 40 and not tables) or (large_image and not has_digital_schedule)):
                page_class = "IMAGE_ONLY"
                scanned_pages += 1
                reasons.append(f"Image/scanned content detected on page {page_no}; manual review required.")
            elif large_image and has_digital_schedule:
                page_class = "MIXED"
                mixed_page_meta.append((page_no + page_offset, max_image_ratio, len(page_text.strip())))
            else:
                page_class = "DIGITAL"
            page_classifications.append(page_class)

            page_has_schedule_header = False
            page_doors_before = len(doors)
            # P2-01: Do NOT suppress tables on subsequent pages just because an earlier page had pipe cards.
            if not page_has_pipe_card_header:
                for table in tables:
                    has_header = any(_is_schedule_header(row) for row in table[:_HEADER_SCAN_ROWS])
                    # P2-09: If a headerless table has mismatched column count or looks like a legend/appendix table, reset inheritance.
                    if not has_header and inherited_schedule_keys is not None:
                        if not table or not table[0] or len(table[0]) != len(inherited_schedule_keys):
                            inherited_schedule_keys = None
                    records = _table_records(
                        table,
                        inherited_schedule_keys,
                        source_label=f"PDF page {page_no}",
                        extra_reasons=reasons,
                    )
                    if records is None:
                        if table and any(any(str(c or "").strip() for c in r) for r in table[:2]):
                            inherited_schedule_keys = None
                        continue
                    page_has_schedule_header = True
                    if has_header:
                        header_row = next(row for row in table[:_HEADER_SCAN_ROWS] if _is_schedule_header(row))
                        inherited_schedule_keys = [_header_kind(cell) for cell in header_row]
                        schedule_header_pages += 1
                    if not records:
                        reasons.append(f"SCHEDULE_HEADER_NO_VALID_DOOR_ROWS: page {page_no}.")
                    for row in records:
                        review_reason = row.get("__parser_review_reason__")
                        if review_reason:
                            rejected_schedule_rows += 1
                            reasons.append(f"{review_reason} Page {page_no}.")
                            continue
                        parsed_door = _door(row, page_no + page_offset, allow_unknown_status=True, allow_numeric_id=True, row_index=row.get("__row_index__"))
                        _append_door_reasons(reasons, parsed_door, f"p.{page_no + page_offset}")
                        doors.append(parsed_door)

            # P2-10: Coordinate heuristic with dynamic non-overlapping column ranges (fail closed if ambiguous).
            if not page_has_schedule_header and not page_has_pipe_card_header and page_text:
                words = page.extract_words(x_tolerance=2, y_tolerance=2, keep_blank_chars=False)
                bands: list[list[dict[str, Any]]] = []
                for word in sorted(words, key=lambda item: (item["top"], item["x0"])):
                    if not bands or abs(word["top"] - sum(w["top"] for w in bands[-1]) / len(bands[-1])) > 2.4:
                        bands.append([word])
                    else:
                        bands[-1].append(word)
                header_top = None
                header_band: list[dict[str, Any]] | None = None
                for band in bands:
                    line_text = " ".join(w["text"] for w in band)
                    if re.search(r"\bdoor\s+(?:id|ref|no)\b", line_text, re.I) and re.search(
                        r"\b(?:status|inspection\s+status|survey\s+status|outcome|result)\b", line_text, re.I
                    ):
                        header_top = sum(w["top"] for w in band) / len(band)
                        header_band = band
                        break
                if header_top is not None and header_band is not None:
                    col_ranges = _derive_coordinate_column_ranges(header_band)
                    if col_ranges is None:
                        reasons.append(
                            f"COORDINATE_HEADER_AMBIGUOUS: page {page_no} schedule header columns could not be resolved without overlap; manual review required."
                        )
                    else:
                        door_lo, door_hi = col_ranges["door_id"]
                        stat_lo, stat_hi = col_ranges["status"]
                        loc_rng = col_ranges.get("location")
                        rat_rng = col_ranges.get("rating")
                        fnd_rng = col_ranges.get("findings")
                        for b_idx, band in enumerate(bands):
                            top = sum(w["top"] for w in band) / len(band)
                            if top <= header_top + 4:
                                continue
                            line = sorted(band, key=lambda item: item["x0"])
                            door_id = next((w["text"] for w in line if door_lo <= w["x0"] < door_hi and _is_door_id(w["text"])), None)
                            if not door_id:
                                continue
                            status_words = [w for w in line if stat_lo <= w["x0"] < stat_hi]
                            status = " ".join(w["text"] for w in status_words)
                            location = " ".join(w["text"] for w in line if loc_rng and loc_rng[0] <= w["x0"] < loc_rng[1])
                            rating = " ".join(w["text"] for w in line if rat_rng and rat_rng[0] <= w["x0"] < rat_rng[1])
                            findings = " ".join(w["text"] for w in line if fnd_rng and fnd_rng[0] <= w["x0"] < fnd_rng[1])
                            parsed_door = _door({
                                "door_id": door_id, "location": location, "rating": rating,
                                "status": _status_column_value(status), "findings": findings,
                            }, page_no + page_offset, allow_unknown_status=True, row_index=b_idx + 1)
                            _append_door_reasons(reasons, parsed_door, f"p.{page_no + page_offset}")
                            doors.append(parsed_door)

            # Collect pages containing Bolster/RiskBase pipe-delimited card headers (supports cross-page cards)
            if page_text:
                pipe_card_pages.append((page_no + page_offset, page_text))

            # P2-02: Run vertical key-value door-card extraction INDEPENDENTLY of summary tables and reconcile.
            if page_text:
                card_doors, card_reasons = _parse_door_card_blocks(page_text, page_no + page_offset)
                reasons.extend(card_reasons)
                for parsed_door in card_doors:
                    _reconcile_card_with_existing_doors(doors, parsed_door, reasons, f"p.{page_no + page_offset}")

            # Multi-page metadata & building/site conflict detection
            page_meta = _extract_document_metadata(page_text)
            if page_no == 1 and page_offset == 0:
                metadata = page_meta
                date_issue = _validate_survey_date(metadata.get("survey_date"))
                if date_issue:
                    reasons.append(date_issue)
                jur = metadata.get("jurisdiction")
                if jur and jur not in {"England & Wales", "Wales", "Scotland", "Northern Ireland"}:
                    reasons.append(f"UNRECOGNIZED_JURISDICTION: '{jur}' requires manual confirmation.")
            else:
                for key in ("site_name", "site_address", "end_client_name", "jurisdiction"):
                    prev_val = metadata.get(key)
                    new_val = page_meta.get(key)
                    if new_val and prev_val and new_val.casefold() != prev_val.casefold():
                        reasons.append(
                            f"MULTI_SITE_OR_BLOCK_CONFLICT: page {page_no} declares different {key} ('{new_val}' vs '{prev_val}'); manual confirmation required."
                        )
                    elif new_val and not prev_val:
                        metadata[key] = new_val
                if page_meta.get("survey_standard") and not metadata.get("survey_standard"):
                    metadata["survey_standard"] = page_meta["survey_standard"]
                if page_meta.get("total_doors_declared") is not None and metadata.get("total_doors_declared") is None:
                    metadata["total_doors_declared"] = page_meta["total_doors_declared"]

            # Independent census of door-ID tokens on every non-empty schedule/text page
            if page_doors_before < len(doors) or page_has_schedule_header or page_has_pipe_card_header or _extract_census_tokens(page_text):
                # Avoid counting cover/metadata-only pages unless schedule tokens actually appear
                if page_doors_before < len(doors) or page_has_schedule_header or page_has_pipe_card_header or re.search(r"(?i)\b(?:door[- ]by[- ]door|door\s+schedule|block\s+[a-z0-9])\b", page_text):
                    census_ids.extend(_extract_census_tokens(page_text))

    # Parse pipe-delimited card-per-door stream across all pages and prefer rich cards over summary table stubs.
    if pipe_card_pages:
        stream_cards, stream_reasons = _parse_pipe_card_stream(pipe_card_pages)
        reasons.extend(stream_reasons)
        if stream_cards:
            schedule_marker_pages = len({c["page"] for c in stream_cards})
            by_id: dict[str, dict[str, Any]] = {}
            for d in doors:
                by_id[str(d["door_id"]).upper()] = d
            merged: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for card in stream_cards:
                cid = str(card["door_id"]).upper()
                summary_row = by_id.get(cid)
                if summary_row:
                    if not card.get("floor") and summary_row.get("floor"):
                        card["floor"] = summary_row["floor"]
                    if not card.get("rating") and summary_row.get("rating"):
                        card["rating"] = summary_row["rating"]
                    if str(summary_row.get("status") or "").lower() == "pass" and (
                        str(card.get("status") or "").lower() == "fail" or card.get("pass_defect_contradiction")
                    ):
                        card["pass_defect_contradiction"] = True
                        card["original_status"] = "pass"
                        reasons.append(
                            f"p.{card['page']} ({cid}): PASS_STATUS_DEFECT_CONTRADICTION — summary row marked PASS while pipe card records FAIL/defects."
                        )
                card.pop("_source_kind", None)
                _append_door_reasons(reasons, card, f"p.{card['page']}")
                merged.append(card)
                seen_ids.add(cid)
            for d in doors:
                if str(d["door_id"]).upper() not in seen_ids:
                    merged.append(d)
            doors = merged

    if not doors:
        reasons.append(
            "ZERO_DOORS_DIAGNOSTIC: no valid records extracted; "
            f"schedule_header_pages={schedule_header_pages}; "
            f"schedule_marker_pages={schedule_marker_pages}; "
            f"scanned_pages={scanned_pages}; rejected_schedule_rows={rejected_schedule_rows}."
        )
        if not scanned_pages:
            reasons.append("No confirmed Door Schedule rows were extracted; manual review required.")

    raw_unique_census = list(dict.fromkeys(census_ids))
    # Do not double-count bare base Door IDs mentioned in prose when block-qualified variants exist (e.g. FD-01 vs FD-01 (BLOCK A)).
    unique_census_ids = [
        tok for tok in raw_unique_census
        if "(" in tok or not any(other.startswith(f"{tok} (") for other in raw_unique_census)
    ]
    # P4-13: Set-based independent census identity parity (catches same-count different-ID mismatches!).
    parsed_unique_ids = list(dict.fromkeys(str(d["door_id"]).strip().upper() for d in doors))
    census_set = {str(cid).strip().upper() for cid in unique_census_ids}
    parsed_set = set(parsed_unique_ids)
    missing_from_extracted = sorted(census_set - parsed_set) if census_set else []
    extra_in_extracted = sorted(parsed_set - census_set) if census_set else []
    if census_set and (missing_from_extracted or extra_in_extracted):
        reasons.append(
            f"HOLD_EXTRACTION_INCOMPLETE: independent census ID mismatch — "
            f"found {len(unique_census_ids)} vs {len(parsed_unique_ids)} extracted "
            f"(missing={missing_from_extracted[:10]}, extra={extra_in_extracted[:10]})."
        )
    # P2-04 refinement: Classify MIXED pages into HARD HOLD (full-page scan overlay / sparse text / zero extracted doors)
    # vs non-blocking EVIDENCE_PHOTOS_PRESENT advisory (verified digital door cards with embedded photos).
    evidence_photo_pages: list[int] = []
    for m_page_no, m_ratio, m_text_len in mixed_page_meta:
        page_doors = [d for d in doors if d.get("page") == m_page_no]
        has_verified_door = any(
            d.get("door_id") and d.get("rating") and d.get("status") not in {None, "", "unknown"}
            for d in page_doors
        )
        if has_verified_door and m_ratio < 0.60 and m_text_len >= 80:
            evidence_photo_pages.append(m_page_no)
        else:
            reasons.append(
                f"MIXED_PAGE_LARGE_IMAGE_REVIEW: page {m_page_no} contains a large embedded image alongside digital text/schedule; manual OCR review required."
            )
    if evidence_photo_pages:
        pages_csv = ", ".join(str(p) for p in sorted(dict.fromkeys(evidence_photo_pages)))
        advisory_warnings.append(
            f"EVIDENCE_PHOTOS_PRESENT: page(s) {pages_csv} contain embedded door evidence photos alongside verified digital door records."
        )

    hold = bool(reasons or scanned_pages or not doors)
    return metadata | {
        "doors": doors,
        "_parser": "pdfplumber-deterministic",
        "_review_reasons": list(dict.fromkeys(reasons)),
        "advisory_warnings": list(dict.fromkeys(advisory_warnings)),
        "_security_flags": list(dict.fromkeys(security_flags)),
        "page_classifications": page_classifications,
        "scanned_pages": scanned_pages,
        "census": {
            "independent_total": len(unique_census_ids) if unique_census_ids else None,
            "raw_row_mentions": len(census_ids),
            "unique_ids": unique_census_ids,
            "missing_ids": missing_from_extracted,
            "extra_ids": extra_in_extracted,
        },
        "needs_review": hold,
        "release_state": "HOLD_TIER_B_MANUAL" if hold else "READY",
        "quote_blocked": hold or not doors,
    }


def _decode_csv_bytes(data: bytes) -> tuple[str, str, list[str]]:
    """Decode CSV with UK-safe fallback chain: UTF-16 BOM -> UTF-8-SIG -> UTF-8 -> CP1252 -> Latin-1."""
    reasons: list[str] = []
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
            if _MOJIBAKE_RE.search(text):
                reasons.append("CSV_ENCODING_CORRUPTION: replacement characters or mojibake detected in UTF-16 CSV; manual review required.")
            return text, "utf-16", reasons
        except UnicodeDecodeError:
            reasons.append("ENCODING_DECODE_WARNING: UTF-16 BOM detected but decode failed; manual review required.")
    if b"\x00" in data:
        reasons.append("BINARY_OR_NUL_BYTES_DETECTED: CSV contains NUL bytes; manual review required.")
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = data.decode(encoding)
            if encoding == "latin-1":
                reasons.append("ENCODING_FALLBACK_LATIN1: CSV required Latin-1 fallback decoding; manual review required.")
            if _MOJIBAKE_RE.search(text):
                reasons.append(f"CSV_ENCODING_CORRUPTION: replacement characters or mojibake detected ({encoding}); manual review required.")
            return text, encoding, reasons
        except UnicodeDecodeError:
            continue
    reasons.append("ENCODING_FALLBACK_LATIN1: CSV required lossy Latin-1 decoding; manual review required.")
    return data.decode("latin-1", errors="replace"), "latin-1", reasons


def _detect_csv_delimiter(sample: str) -> str:
    """Safely detect delimiter across ',', ';', '\\t', '|' using parsed logical records (respects quoted multiline fields)."""
    if not sample or not sample.strip():
        return ","
    candidates = (",", ";", "\t", "|")
    # First pass: prefer any delimiter that produces a genuine schedule header row within the first 25 logical records.
    for delim in candidates:
        try:
            reader = csv.reader(io.StringIO(sample), delimiter=delim, strict=True)
            parsed_sample = []
            for row in reader:
                if any(str(c or "").strip() for c in row):
                    parsed_sample.append(row)
                if len(parsed_sample) >= _HEADER_SCAN_ROWS:
                    break
        except csv.Error:
            continue
        if any(_is_schedule_header(row) for row in parsed_sample):
            return delim
    # Second pass: score delimiter consistency across logical records (ignoring lines inside quotes).
    best_delim, best_score = ",", -1
    for delim in candidates:
        try:
            reader = csv.reader(io.StringIO(sample), delimiter=delim, strict=False)
            widths = []
            for row in reader:
                if any(str(c or "").strip() for c in row):
                    widths.append(len(row))
                if len(widths) >= 15:
                    break
        except csv.Error:
            continue
        if widths and max(widths) >= 2:
            mode_w = max(set(widths), key=widths.count)
            consistency = widths.count(mode_w)
            score = consistency * 10 + mode_w
            if mode_w >= 2 and score > best_score:
                best_delim, best_score = delim, score
    return best_delim


def parse_csv_bytes(data: bytes) -> dict[str, Any]:
    decoded, encoding, decode_reasons = _decode_csv_bytes(data)
    reasons: list[str] = list(decode_reasons)
    advisory_warnings: list[str] = []
    delimiter = _detect_csv_delimiter(decoded[:32768])

    # Strict CSV parsing catches unclosed quotes / malformed quoting before rows are swallowed.
    malformed_quoting = False
    try:
        rows = list(csv.reader(io.StringIO(decoded), delimiter=delimiter, strict=True))
    except csv.Error as exc:
        malformed_quoting = True
        reasons.append(f"HOLD_EXTRACTION_INCOMPLETE: CSV_MALFORMED_QUOTING — strict CSV parse error ({exc}); manual review required.")
        rows = list(csv.reader(io.StringIO(decoded), delimiter=delimiter, strict=False))
    if not malformed_quoting and decoded.count('"') % 2 != 0:
        reasons.append("HOLD_EXTRACTION_INCOMPLETE: CSV_MALFORMED_QUOTING — unbalanced quotes detected; rows may be swallowed.")

    if not rows:
        raise ValueError("CSV is missing a header row")

    header_idx = None
    for idx, row in enumerate(rows[:_HEADER_SCAN_ROWS]):
        if _is_schedule_header(row):
            header_idx = idx
            break
    header_found = header_idx is not None
    if header_idx is None:
        header_idx = 0
        reasons.append("CSV_HEADER_NOT_FOUND: no valid fire-door schedule header row detected in CSV; manual review required.")

    raw_header = rows[header_idx]
    if not any(str(h or "").strip() for h in raw_header):
        raise ValueError("CSV is missing a header row")

    preamble_lines = [
        " ".join(str(c).strip() for c in r if c is not None and str(c).strip())
        for r in rows[:header_idx]
    ]
    preamble_text = "\n".join(ln for ln in preamble_lines if ln)
    metadata = _extract_document_metadata(preamble_text)
    _apply_common_meta_and_note_checks(metadata, preamble_text, reasons, "CSV preamble")

    # Independent raw candidate row count (before _table_records parsing)
    raw_data_rows = [
        r for r in rows[header_idx + 1:]
        if r and any(str(c or "").strip() for c in r)
    ]
    # Check inconsistent column widths across logical data rows (truncated/corrupt rows)
    expected_cols = len(raw_header)
    if header_found and expected_cols >= 2 and raw_data_rows:
        short_rows = [
            header_idx + 2 + i for i, r in enumerate(raw_data_rows)
            if len(r) < expected_cols - 1
        ]
        if short_rows:
            reasons.append(
                f"CSV_TRUNCATED_OR_RAGGED_ROWS: {len(short_rows)} row(s) have fewer columns than header ({expected_cols}); manual review required."
            )

    # Check raw line-level Door IDs inside swallowed quoted cells
    raw_text_after_header = "\n".join("\n".join(r) for r in raw_data_rows)
    raw_census_ids = list(dict.fromkeys(_extract_census_tokens(raw_text_after_header)))
    if len(raw_data_rows) > 0 and any("\n" in str(c) and len(str(c).splitlines()) >= 3 and re.search(r"(?i)\bFD[-_ ]?\d+", str(c)) for r in raw_data_rows for c in r):
        if "HOLD_EXTRACTION_INCOMPLETE" not in " ".join(reasons):
            reasons.append("HOLD_EXTRACTION_INCOMPLETE: CSV_MALFORMED_QUOTING — multi-line cell contains embedded door records.")

    records = _table_records(
        rows[header_idx:],
        source_label="CSV",
        extra_reasons=reasons,
        advisory_warnings=advisory_warnings,
    )
    doors: list[dict[str, Any]] = []
    rejected_schedule_rows = 0
    if records is not None:
        for row in records:
            review_reason = row.get("__parser_review_reason__")
            if review_reason:
                rejected_schedule_rows += 1
                reasons.append(review_reason)
                continue
            parsed = _door(row, 1, allow_unknown_status=True, source_tab="CSV", row_index=row.get("__row_index__"))
            _append_door_reasons(reasons, parsed, "CSV")
            doors.append(parsed)
    else:
        keys = [_header_kind(h) for h in raw_header]
        reasons.extend(
            _check_header_anomalies(
                raw_header, keys, "CSV", data_rows=raw_data_rows, advisory_warnings=advisory_warnings
            )
        )
        for r_idx, values in enumerate(raw_data_rows, start=header_idx + 2):
            normalized: dict[str, Any] = {}
            for i in range(min(len(keys), len(values))):
                if keys[i] and keys[i] not in normalized:
                    normalized[keys[i]] = values[i]
            if any(str(v or "").strip() for v in normalized.values()):
                try:
                    parsed = _door(normalized, 1, allow_unknown_status=True, source_tab="CSV", row_index=r_idx)
                    _append_door_reasons(reasons, parsed, "CSV")
                    doors.append(parsed)
                except ValueError:
                    rejected_schedule_rows += 1
                    reasons.append(f"UNPARSEABLE_DOOR_ROW: CSV row {r_idx} has unsupported Door ID reference.")

    if not doors:
        reasons.append(f"ZERO_DOORS_DIAGNOSTIC: no valid records extracted from CSV; rejected_schedule_rows={rejected_schedule_rows}.")

    independent_total = len(raw_census_ids) if raw_census_ids else (len({d["door_id"] for d in doors}) if doors else None)
    if raw_census_ids and len(raw_census_ids) > len({d["door_id"] for d in doors}):
        reasons.append(
            f"HOLD_EXTRACTION_INCOMPLETE: independent census found {len(raw_census_ids)} unique Door IDs vs {len({d['door_id'] for d in doors})} extracted."
        )
    hold = bool(reasons or not doors)
    return metadata | {
        "doors": doors,
        "_parser": f"csv-deterministic({encoding})",
        "_review_reasons": list(dict.fromkeys(reasons)),
        "advisory_warnings": list(dict.fromkeys(advisory_warnings)),
        "_security_flags": [],
        "census": {"independent_total": independent_total},
        "needs_review": hold,
        "release_state": "HOLD_TIER_B_MANUAL" if hold else "READY",
        "quote_blocked": hold or not doors,
    }


def _normalise_xlsx_cell(val: Any) -> Any:
    import datetime as _dt
    if isinstance(val, _dt.datetime):
        return val.date().isoformat()
    if isinstance(val, _dt.date):
        return val.isoformat()
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


def _hidden_column_indices(sheet) -> set[int]:
    """Return 1-based column indices hidden via column_dimensions (including ranges and zero-width)."""
    from openpyxl.utils import column_index_from_string
    hidden: set[int] = set()
    for col_key, dim in getattr(sheet, "column_dimensions", {}).items():
        width = getattr(dim, "width", None)
        is_hidden = bool(getattr(dim, "hidden", False)) or (width is not None and width == 0)
        if not is_hidden:
            continue
        min_col = getattr(dim, "min", None)
        max_col = getattr(dim, "max", None)
        if isinstance(min_col, int) and isinstance(max_col, int) and 1 <= min_col <= max_col:
            # Cap expansion against malformed huge ranges (e.g. A:XFD)
            for c_idx in range(min_col, min(max_col, MAX_XLSX_COLS + 10) + 1):
                hidden.add(c_idx)
        else:
            try:
                hidden.add(column_index_from_string(str(col_key)))
            except Exception:
                continue
    return hidden


def _is_external_formula(formula_text: Any) -> bool:
    s = str(formula_text or "")
    return bool(re.search(r"(?i)(?:\[[^\]]+\]|https?://|webservice\s*\(|dde\s*\(|cmd\|)", s))


def _is_formula_error_value(val: Any) -> bool:
    return isinstance(val, str) and val.strip().upper() in _XLSX_ERROR_TOKENS


def _classify_xlsx_sheet(title: str, grid: list[list[Any]]) -> str:
    """Classify worksheet deterministically: archive_backup | summary_dashboard | authoritative_schedule | notes_blank | unclassified."""
    low = re.sub(r"\s+", " ", (title or "").strip().lower())
    if re.search(r"\b(?:archive|backup|old|superseded|template|example|sample|prev(?:ious)?|copy\s+of|v\d+\s*old|draft)\b", low):
        return "archive_backup"
    if re.search(r"\b(?:summary|dashboard|overview|totals?|executive|kpi|cover|contents|index)\b", low):
        return "summary_dashboard"
    has_header = any(_is_schedule_header(r) for r in grid[:_HEADER_SCAN_ROWS])
    if has_header:
        return "authoritative_schedule"
    non_empty = [c for r in grid for c in r if c is not None and str(c).strip() != ""]
    if not non_empty:
        return "notes_blank"
    # Check if an unclassified sheet contains door-like rows
    all_text = "\n".join(str(c) for c in non_empty[:500])
    if len(_extract_census_tokens(all_text)) >= 2:
        return "unclassified_doors"
    return "notes_blank"


def _extract_summary_declared_total(grid: list[list[Any]]) -> int | None:
    """Extract an explicit total door count from a Summary/Dashboard worksheet, if present."""
    for row in grid[:60]:
        for i, val in enumerate(row):
            label = str(val or "").strip().lower()
            if re.search(r"\b(?:total\s+(?:no\.?\s*of\s+)?doors?|doors?\s+surveyed|door\s+count|total\s+surveyed)\b", label):
                for nxt in row[i + 1:i + 4]:
                    if isinstance(nxt, (int, float)) and not isinstance(nxt, bool) and nxt >= 0:
                        return int(nxt)
                    if isinstance(nxt, str) and re.fullmatch(r"\d+", nxt.strip()):
                        return int(nxt.strip())
    return None


def _extract_xlsx_sheet_rows(
    sheet,
    raw_sheet=None,
) -> tuple[list[list[Any]], dict[str, Any]]:
    """Read visible rows using sparse bounded iteration (P3-06), expanding merges and inspecting
    hidden rows/columns (P3-04), all formulas (P3-05), and cell comments (P3-07).
    """
    info: dict[str, Any] = {
        "non_empty_hidden_rows": [],
        "hidden_col_data": [],
        "hidden_col_empty": [],
        "uncached_formulas": [],
        "error_formulas": [],
        "external_formulas": [],
        "cached_formulas": [],
        "substantive_comments": [],
        "admin_comments": [],
        "budget_exceeded": False,
    }
    cells_map = getattr(sheet, "_cells", None) or {}
    raw_cells_map = getattr(raw_sheet, "_cells", None) or {} if raw_sheet is not None else {}

    # Collect actually populated coordinates (defeats inflated max_row/max_column e.g. XFD1048576!)
    populated_coords: set[tuple[int, int]] = set()
    visited = 0
    for (r, c), cell in cells_map.items():
        visited += 1
        if visited > MAX_XLSX_VISITED_CELLS:
            info["budget_exceeded"] = True
            return [], info
        val = cell.value
        comment = getattr(cell, "comment", None)
        if (val is not None and str(val).strip() != "") or comment is not None:
            populated_coords.add((r, c))
    for (r, c), raw_cell in raw_cells_map.items():
        visited += 1
        if visited > MAX_XLSX_VISITED_CELLS:
            info["budget_exceeded"] = True
            return [], info
        val = raw_cell.value
        if raw_cell.data_type == "f" or (val is not None and str(val).strip() != ""):
            populated_coords.add((r, c))

    if not populated_coords:
        return [], info

    actual_max_r = max(r for r, _c in populated_coords)
    actual_max_c = max(c for _r, c in populated_coords)
    if actual_max_r > MAX_XLSX_ROWS or actual_max_c > MAX_XLSX_COLS:
        info["budget_exceeded"] = True
        return [], info

    merged_values: dict[tuple[int, int], Any] = {}
    for merged_range in list(getattr(sheet.merged_cells, "ranges", [])):
        if merged_range.max_row > MAX_XLSX_ROWS or merged_range.max_col > MAX_XLSX_COLS:
            info["budget_exceeded"] = True
            return [], info
        top_val = _normalise_xlsx_cell(sheet.cell(merged_range.min_row, merged_range.min_col).value)
        if top_val is not None:
            for r in range(merged_range.min_row, merged_range.max_row + 1):
                for c in range(merged_range.min_col, merged_range.max_col + 1):
                    merged_values[(r, c)] = top_val

    hidden_rows = {
        r_idx for r_idx, dim in getattr(sheet, "row_dimensions", {}).items()
        if getattr(dim, "hidden", False)
    }
    hidden_cols = _hidden_column_indices(sheet)
    # Inspect hidden columns strictly within populated coordinates (fast even for A:XFD hidden ranges)
    hidden_col_populated: set[int] = set()
    for (r, c) in populated_coords:
        if c in hidden_cols:
            cell = cells_map.get((r, c))
            raw_cell = raw_cells_map.get((r, c))
            v = cell.value if cell is not None else (raw_cell.value if raw_cell is not None else None)
            if v is not None and str(v).strip() != "":
                hidden_col_populated.add(c)
    for c in sorted(hidden_cols):
        if c <= actual_max_c:
            if c in hidden_col_populated:
                info["hidden_col_data"].append(c)
            else:
                info["hidden_col_empty"].append(c)

    # Check comments (cell.comment) on populated cells
    for (r, c) in sorted(populated_coords):
        cell = cells_map.get((r, c))
        comment = getattr(cell, "comment", None) if cell is not None else None
        if comment is None:
            continue
        ctext = str(getattr(comment, "text", "") or "").strip()
        if not ctext:
            continue
        coord = f"R{r}C{c}"
        if _SUBSTANTIVE_COMMENT_RE.search(ctext):
            info["substantive_comments"].append((coord, ctext[:200]))
        else:
            info["admin_comments"].append((coord, ctext[:200]))

    grid: list[list[Any]] = []
    for r in range(1, actual_max_r + 1):
        if r in hidden_rows:
            if any((r, c) in populated_coords for c in range(1, actual_max_c + 1)):
                row_has_text = any(
                    (cells_map.get((r, c)) is not None and cells_map[(r, c)].value is not None and str(cells_map[(r, c)].value).strip())
                    for c in range(1, actual_max_c + 1)
                )
                if row_has_text:
                    info["non_empty_hidden_rows"].append(r)
            continue
        row_vals = []
        for c in range(1, actual_max_c + 1):
            cell = cells_map.get((r, c))
            val = merged_values.get((r, c), _normalise_xlsx_cell(cell.value) if cell is not None else None)
            raw_cell = raw_cells_map.get((r, c)) if raw_sheet is not None else None
            if raw_cell is not None and (raw_cell.data_type == "f" or (isinstance(raw_cell.value, str) and raw_cell.value.startswith("="))):
                coord = f"R{r}C{c}"
                f_text = str(raw_cell.value or "")
                if _is_external_formula(f_text):
                    info["external_formulas"].append((coord, f_text[:120]))
                if val is None:
                    info["uncached_formulas"].append((coord, f_text[:120]))
                    if f_text.strip():
                        val = f_text
                elif _is_formula_error_value(val):
                    info["error_formulas"].append((coord, str(val)))
                else:
                    info["cached_formulas"].append((coord, c))
            elif val is None and raw_cell is not None and isinstance(raw_cell.value, str) and raw_cell.value.strip():
                val = raw_cell.value
            elif _is_formula_error_value(val):
                info["error_formulas"].append((f"R{r}C{c}", str(val)))
            row_vals.append(val)
        grid.append(row_vals)
    return grid, info


def _extract_threaded_comments(xml_entries: dict[str, bytes]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Parse OOXML xl/threadedComments/*.xml comments (P3-07)."""
    substantive: list[tuple[str, str]] = []
    admin: list[tuple[str, str]] = []
    for name, xml_bytes in xml_entries.items():
        if not re.match(r"^xl/threadedComments/threadedComment\d*\.xml$", name, re.I):
            continue
        try:
            root = ET.fromstring(xml_bytes)  # noqa: S314 # nosec B314
        except ET.ParseError:
            continue
        for elem in root.iter():
            local = elem.tag.rsplit("}", 1)[-1]
            if local == "threadedComment":
                ref = elem.attrib.get("ref") or name
                txt = " ".join(t.strip() for t in elem.itertext() if t and t.strip())
                if not txt:
                    continue
                if _SUBSTANTIVE_COMMENT_RE.search(txt):
                    substantive.append((ref, txt[:200]))
                else:
                    admin.append((ref, txt[:200]))
    return substantive, admin


def parse_xlsx_bytes(data: bytes) -> dict[str, Any]:
    if not data:
        raise ValueError("XLSX file is empty (0 bytes)")
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError("Input is not a valid XLSX archive")
    security_flags: list[str] = []
    advisory_warnings: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml_entries = _safe_zip_read_all_xml(zf, _MAX_DOCX_UNCOMPRESSED_BYTES, "XLSX")
        if any(n.lower().endswith("vbaproject.bin") for n in zf.namelist()):
            security_flags.append("XLSM_MACROS_DETECTED")
    threaded_sub, threaded_admin = _extract_threaded_comments(xml_entries)

    book = load_workbook(io.BytesIO(data), read_only=False, data_only=True)
    raw_book = load_workbook(io.BytesIO(data), read_only=False, data_only=False)
    try:
        reasons: list[str] = []
        # P3-14 practical calibration override: never execute macros; record in advisory_warnings
        # and only HARD HOLD if the workbook also has uncached formulas, hidden defect data, or XML security violations.
        if "XLSM_MACROS_DETECTED" in security_flags:
            advisory_warnings.append(
                "XLSM_MACROS_IGNORED: macro-enabled workbook (xl/vbaProject.bin) parsed safely without executing macros."
            )
        for ref, txt in threaded_sub:
            reasons.append(f"XLSX_SCHEDULE_COMMENT_REVIEW: threaded comment at {ref}: {txt}")
        for ref, txt in threaded_admin:
            advisory_warnings.append(f"XLSX_ADMIN_COMMENT_ADVISORY: threaded note at {ref}: {txt}")

        hidden_sheets = [ws.title for ws in book.worksheets if ws.sheet_state != "visible"]
        if hidden_sheets:
            reasons.append(f"Hidden worksheet(s) ignored during ingestion: {', '.join(hidden_sheets)}.")

        metadata: dict[str, Any] = _empty_metadata()
        survey_tabs: list[tuple[str, list[dict[str, Any]]]] = []
        summary_tabs_totals: list[tuple[str, int | None]] = []
        all_census_ids: list[str] = []
        rejected_schedule_rows = 0

        for ws in book.worksheets:
            if ws.sheet_state != "visible":
                continue
            raw_ws = raw_book[ws.title] if ws.title in raw_book.sheetnames else None
            grid, sinfo = _extract_xlsx_sheet_rows(ws, raw_ws)
            if sinfo["budget_exceeded"]:
                reasons.append(
                    f"XLSX_RESOURCE_BUDGET_EXCEEDED: worksheet '{ws.title}' exceeded bounded row/column/cell budget; manual review required."
                )
                continue
            if sinfo["non_empty_hidden_rows"]:
                reasons.append(
                    f"HIDDEN_ROWS_SKIPPED:{ws.title}:{len(sinfo['non_empty_hidden_rows'])} hidden non-empty row(s) skipped; manual review required."
                )
            if sinfo["hidden_col_data"]:
                reasons.append(
                    f"HIDDEN_XLSX_COLUMN_DATA:{ws.title}: hidden column(s) {sinfo['hidden_col_data']} contain non-empty data; manual review required."
                )
            if sinfo["hidden_col_empty"]:
                advisory_warnings.append(
                    f"HIDDEN_XLSX_COLUMN_EMPTY:{ws.title}: empty/formatting-only hidden column(s) {sinfo['hidden_col_empty']} ignored."
                )
            if sinfo["uncached_formulas"]:
                reasons.append(
                    f"XLSX_UNCACHED_FORMULA:{ws.title}:{len(sinfo['uncached_formulas'])} formula cell(s) lack cached values; manual review required."
                )
            if sinfo["error_formulas"]:
                reasons.append(
                    f"XLSX_FORMULA_ERROR:{ws.title}:{len(sinfo['error_formulas'])} formula error cell(s) detected ({sinfo['error_formulas'][0][1]}); manual review required."
                )
            if sinfo["external_formulas"]:
                reasons.append(
                    f"XLSX_EXTERNAL_FORMULA:{ws.title}:{len(sinfo['external_formulas'])} external-link formula cell(s) detected; manual review required."
                )
            if sinfo["cached_formulas"]:
                cols = sorted({c for _coord, c in sinfo["cached_formulas"]})
                advisory_warnings.append(
                    f"XLSX_CACHED_FORMULAS_PRESENT:{ws.title}:{len(sinfo['cached_formulas'])} formula cell(s) with valid cached values (cols {cols})."
                )
            for coord, ctext in sinfo["substantive_comments"]:
                reasons.append(f"XLSX_SCHEDULE_COMMENT_REVIEW:{ws.title} {coord}: {ctext}")
            for coord, ctext in sinfo["admin_comments"]:
                advisory_warnings.append(f"XLSX_ADMIN_COMMENT_ADVISORY:{ws.title} {coord}: {ctext}")

            tab_kind = _classify_xlsx_sheet(ws.title, grid)
            if tab_kind == "archive_backup":
                advisory_warnings.append(
                    f"XLSX_ARCHIVE_TAB_EXCLUDED: '{ws.title}' classified as archive/backup/template and excluded from extraction."
                )
                continue
            if tab_kind == "summary_dashboard":
                summary_tabs_totals.append((ws.title, _extract_summary_declared_total(grid)))
                continue
            if tab_kind == "unclassified_doors":
                reasons.append(
                    f"XLSX_UNCLASSIFIED_DOOR_TAB: worksheet '{ws.title}' contains door-like references without a recognized schedule header; manual review required."
                )
                continue

            header_idx = None
            for idx, row in enumerate(grid[:_HEADER_SCAN_ROWS]):
                if _is_schedule_header(row):
                    header_idx = idx
                    break
            if header_idx is None:
                continue

            preamble_text = "\n".join(
                " ".join(str(c).strip() for c in r if c is not None and str(c).strip())
                for r in grid[:header_idx]
            )
            tab_meta = _extract_document_metadata(preamble_text)
            if not any(metadata.values()):
                metadata = tab_meta
                _apply_common_meta_and_note_checks(metadata, preamble_text, reasons, f"XLSX {ws.title}")
            else:
                _apply_common_meta_and_note_checks(tab_meta, preamble_text, reasons, f"XLSX {ws.title}")

            # Collect raw census tokens across schedule rows
            raw_after = "\n".join(str(c or "") for r in grid[header_idx + 1:] for c in r)
            all_census_ids.extend(_extract_census_tokens(raw_after))

            records = _table_records(
                grid[header_idx:],
                source_label=f"XLSX {ws.title}",
                extra_reasons=reasons,
                advisory_warnings=advisory_warnings,
            )
            if records is None:
                continue
            tab_doors: list[dict[str, Any]] = []
            for row in records:
                review_reason = row.get("__parser_review_reason__")
                if review_reason:
                    rejected_schedule_rows += 1
                    reasons.append(review_reason)
                    continue
                parsed = _door(row, 1, allow_unknown_status=True, source_tab=ws.title, row_index=row.get("__row_index__"))
                _append_door_reasons(reasons, parsed, ws.title)
                tab_doors.append(parsed)
            if tab_doors:
                survey_tabs.append((ws.title, tab_doors))

        if not survey_tabs:
            # If budget exceeded on all sheets, return clean HOLD instead of crashing.
            if any("XLSX_RESOURCE_BUDGET_EXCEEDED" in r for r in reasons):
                return metadata | {
                    "doors": [],
                    "_parser": "xlsx-deterministic",
                    "_review_reasons": list(dict.fromkeys(reasons)),
                    "advisory_warnings": list(dict.fromkeys(advisory_warnings)),
                    "_security_flags": security_flags,
                    "census": {"independent_total": None},
                    "needs_review": True,
                    "release_state": "HOLD_TIER_B_MANUAL",
                    "quote_blocked": True,
                }
            # Fallback: try active sheet row 1 (passing raw_ws!)
            ws = book.active
            raw_ws = raw_book[ws.title] if ws.title in raw_book.sheetnames else None
            grid, _sinfo = _extract_xlsx_sheet_rows(ws, raw_ws)
            if not grid:
                raise ValueError("XLSX is missing a header row")
            keys = [_header_kind(val) for val in grid[0]]
            reasons.extend(
                _check_header_anomalies(
                    grid[0], keys, f"XLSX {ws.title}", data_rows=grid[1:], advisory_warnings=advisory_warnings
                )
            )
            tab_doors = []
            for r_idx, values in enumerate(grid[1:], start=2):
                normalized: dict[str, Any] = {}
                for i in range(min(len(keys), len(values))):
                    if keys[i] and keys[i] not in normalized:
                        normalized[keys[i]] = values[i]
                if any(v is not None and str(v).strip() for v in normalized.values()):
                    try:
                        parsed = _door(normalized, 1, allow_unknown_status=True, source_tab=ws.title, row_index=r_idx)
                        _append_door_reasons(reasons, parsed, ws.title)
                        tab_doors.append(parsed)
                    except ValueError:
                        rejected_schedule_rows += 1
                        reasons.append(f"UNPARSEABLE_DOOR_ROW: XLSX {ws.title} row {r_idx} has unsupported Door ID reference.")
            if not tab_doors:
                raise ValueError("XLSX contains no door records")
            survey_tabs.append((ws.title, tab_doors))

        if len(survey_tabs) > 1:
            tab_names = ", ".join(name for name, _ in survey_tabs)
            reasons.append(
                f"CONFLICTING_SURVEY_TABS: Multiple schedule worksheets detected ({tab_names}); manual confirmation required."
            )

        doors = [d for _name, tab_doors in survey_tabs for d in tab_doors]

        # P3-03: Reconcile any Summary/Dashboard tab totals against extracted door count.
        for s_title, declared_total in summary_tabs_totals:
            if declared_total is None:
                advisory_warnings.append(
                    f"XLSX_SUMMARY_TAB_RECONCILED: summary/dashboard tab '{s_title}' excluded (no competing schedule rows)."
                )
            elif declared_total == len(doors):
                advisory_warnings.append(
                    f"XLSX_SUMMARY_TAB_RECONCILED: summary tab '{s_title}' total ({declared_total}) matches extracted doors."
                )
            else:
                reasons.append(
                    f"XLSX_SUMMARY_COUNT_MISMATCH: summary tab '{s_title}' declares {declared_total} doors vs {len(doors)} extracted; manual review required."
                )

        unique_census = list(dict.fromkeys(all_census_ids))
        independent_total = len(unique_census) if unique_census else (len({d["door_id"] for d in doors}) if doors else None)
        if unique_census and len(unique_census) > len({d["door_id"] for d in doors}):
            reasons.append(
                f"HOLD_EXTRACTION_INCOMPLETE: independent census found {len(unique_census)} unique Door IDs vs {len({d['door_id'] for d in doors})} extracted."
            )
        hold = bool(reasons or not doors)
        return metadata | {
            "doors": doors,
            "_parser": "xlsx-deterministic",
            "_review_reasons": list(dict.fromkeys(reasons)),
            "advisory_warnings": list(dict.fromkeys(advisory_warnings)),
            "_security_flags": security_flags,
            "census": {"independent_total": independent_total},
            "needs_review": hold,
            "release_state": "HOLD_TIER_B_MANUAL" if hold else "READY",
            "quote_blocked": hold or not doors,
        }
    finally:
        book.close()
        raw_book.close()


def _is_hidden_docx_run(run_elem, ns: dict[str, str]) -> bool:
    """Return True if a <w:r> run is hidden via vanish/webHidden, white color, or tiny font (<=2pt) (P3-10)."""
    rpr = run_elem.find("w:rPr", ns)
    if rpr is None:
        return False
    if rpr.find("w:vanish", ns) is not None or rpr.find("w:webHidden", ns) is not None:
        val_v = rpr.find("w:vanish", ns)
        if val_v is not None:
            v_attr = val_v.attrib.get(f"{{{ns['w']}}}val", "true").lower()
            if v_attr not in {"false", "0", "off"}:
                return True
        val_w = rpr.find("w:webHidden", ns)
        if val_w is not None:
            w_attr = val_w.attrib.get(f"{{{ns['w']}}}val", "true").lower()
            if w_attr not in {"false", "0", "off"}:
                return True
    color = rpr.find("w:color", ns)
    if color is not None:
        cval = (color.attrib.get(f"{{{ns['w']}}}val") or "").strip().upper().lstrip("#")
        if cval in {"FFFFFF", "WHITE"}:
            return True
    sz = rpr.find("w:sz", ns)
    if sz is not None:
        raw_sz = sz.attrib.get(f"{{{ns['w']}}}val")
        try:
            if raw_sz is not None and float(raw_sz) <= 4.0:  # half-points: 4 => 2pt
                return True
        except ValueError:
            pass
    return False


def _docx_element_text(elem, ns: dict[str, str], hidden_collector: list[str] | None = None) -> str:
    """Extract visible paragraph text preserving <w:br/> as newline and <w:tab/> as space.

    Skips deleted text (<w:del>) and quarantines hidden runs (P3-10) into hidden_collector.
    """
    parts: list[str] = []

    def _walk(node) -> None:
        local = node.tag.rsplit("}", 1)[-1]
        if local == "del":
            # Never silently merge deleted tracked-change text as active schedule content (P3-11).
            return
        if local == "r" and _is_hidden_docx_run(node, ns):
            if hidden_collector is not None:
                ht = "".join(t for t in node.itertext() if t).strip()
                if ht:
                    hidden_collector.append(ht)
            return
        if local == "t" and node.text:
            parts.append(node.text)
            return
        if local in {"br", "cr"}:
            parts.append("\n")
            return
        if local == "tab":
            parts.append(" ")
            return
        for child in node:
            _walk(child)

    _walk(elem)
    return "".join(parts)


def _iter_docx_blocks(container, ns: dict[str, str]):
    """Yield direct blocks including tables/paragraphs inside <w:sdt>/<w:sdtContent> content controls."""
    for child in container:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag in {"p", "tbl"}:
            yield tag, child
        elif tag == "sdt":
            sdt_content = child.find("w:sdtContent", ns)
            if sdt_content is not None:
                yield from _iter_docx_blocks(sdt_content, ns)


def _extract_docx_table(
    tbl_elem,
    ns: dict[str, str],
    *,
    hidden_collector: list[str],
    nested_tables_out: list[Any],
) -> tuple[list[list[str]], bool]:
    """Extract rows from a DOCX <w:tbl> and recursively collect any nested <w:tbl> inside <w:tc> (P3-09)."""
    table_rows: list[list[str]] = []
    merged_detected = False
    for tr in tbl_elem.findall("w:tr", ns):
        cells: list[str] = []
        for tc in tr.findall("w:tc", ns):
            tc_pr = tc.find("w:tcPr", ns)
            if tc_pr is not None and (tc_pr.find("w:gridSpan", ns) is not None or tc_pr.find("w:vMerge", ns) is not None):
                merged_detected = True
            # Collect nested sub-tables directly inside this cell (P3-09).
            for nested in tc.findall("w:tbl", ns):
                nested_tables_out.append(nested)
            # Join direct <w:p> inside a cell with "\n" so stacked Door IDs/actions stay separated.
            para_texts = [_docx_element_text(p, ns, hidden_collector).strip() for p in tc.findall("w:p", ns)]
            cells.append("\n".join(pt for pt in para_texts if pt))
        table_rows.append(cells)
    return table_rows, merged_detected


def parse_docx_bytes(data: bytes) -> dict[str, Any]:
    """Parse OOXML DOCX tables and paragraphs safely with stdlib zipfile + streaming bounded XML."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    if not data or not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError("Input is not a valid DOCX archive")
    media_entries: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml_entries = _safe_zip_read_all_xml(zf, _MAX_DOCX_UNCOMPRESSED_BYTES, "DOCX")
        media_entries = [n for n in zf.namelist() if n.lower().startswith("word/media/")]
        if "word/document.xml" not in xml_entries:
            raise ValueError("DOCX is missing word/document.xml")
        xml_bytes = xml_entries["word/document.xml"]

    root = ET.fromstring(xml_bytes)  # noqa: S314 # nosec B314
    body = root.find("w:body", ns)
    if body is None:
        raise ValueError("DOCX document body missing")

    paragraphs: list[str] = []
    doors: list[dict[str, Any]] = []
    reasons: list[str] = []
    advisory_warnings: list[str] = []
    security_flags: list[str] = []
    census_tokens: list[str] = []
    hidden_runs: list[str] = []
    inherited_keys: list[str] | None = None
    merged_detected = False
    nested_table_count = 0
    header_footer_texts: list[str] = []
    tracked_change_or_comment = False

    # P3-11: Check tracked changes (<w:ins>/<w:del>) and comment references in body XML.
    for elem in root.iter():
        local = elem.tag.rsplit("}", 1)[-1]
        if local in {"ins", "del", "commentReference", "commentRangeStart"}:
            tracked_change_or_comment = True
            break

    # P3-12: Check headers/footers/comments for metadata, addenda, conflicts, and Word comments.
    for name, extra_xml in xml_entries.items():
        if re.match(r"^word/comments\d*\.xml$", name, re.I):
            c_txt = " ".join(ET.fromstring(extra_xml).itertext()).strip()  # noqa: S314 # nosec B314
            if c_txt:
                tracked_change_or_comment = True
            if _ADDENDUM_RE.search(c_txt):
                reasons.append("Revision addendum detected (DOCX comment); manual reconciliation required.")
            if _CONFLICT_NOTES_RE.search(c_txt):
                reasons.append("Potential conflicting survey notes detected (DOCX comment); manual reconciliation required.")
        elif re.match(r"^word/(?:header|footer)\d*\.xml$", name, re.I):
            hf_txt = " ".join(ET.fromstring(extra_xml).itertext()).strip()  # noqa: S314 # nosec B314
            if hf_txt:
                header_footer_texts.append(hf_txt)
            if _ADDENDUM_RE.search(hf_txt):
                reasons.append("Revision addendum detected (DOCX header/footer); manual reconciliation required.")
            if _CONFLICT_NOTES_RE.search(hf_txt):
                reasons.append("Potential conflicting survey notes detected (DOCX header/footer); manual reconciliation required.")

    if tracked_change_or_comment:
        reasons.append(
            "DOCX_TRACKED_CHANGES_OR_COMMENTS: unaccepted tracked changes (w:ins/w:del) or Word comments detected; manual review required."
        )

    # P3-12: Check textboxes (<w:txbxContent>) for door-bearing content outside normal body/tables.
    textbox_texts: list[str] = []
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "txbxContent":
            tb_txt = " ".join(t.strip() for t in elem.itertext() if t and t.strip())
            if tb_txt:
                textbox_texts.append(tb_txt)
    if textbox_texts:
        tb_joined = "\n".join(textbox_texts)
        if _extract_census_tokens(tb_joined):
            reasons.append(
                "DOCX_TEXTBOX_DOOR_CONTENT: door references found inside Word textbox(es) (w:txbxContent); manual reconciliation required."
            )
        else:
            advisory_warnings.append(
                f"DOCX_TEXTBOX_PRESENT: {len(textbox_texts)} non-door textbox element(s) detected in DOCX."
            )

    def _process_docx_table(tbl_elem, *, source_label: str = "DOCX table") -> None:
        nonlocal inherited_keys, merged_detected, nested_table_count
        nested_queue: list[Any] = []
        table_rows, has_merged = _extract_docx_table(
            tbl_elem, ns, hidden_collector=hidden_runs, nested_tables_out=nested_queue
        )
        if has_merged:
            merged_detected = True

        has_header = any(_is_schedule_header(r) for r in table_rows[:_HEADER_SCAN_ROWS])
        records = _table_records(
            table_rows,
            inherited_keys,
            source_label=source_label,
            extra_reasons=reasons,
            advisory_warnings=advisory_warnings,
        )
        if records is not None:
            header_idx_docx = next((i for i, r in enumerate(table_rows[:_HEADER_SCAN_ROWS]) if _is_schedule_header(r)), None)
            if has_header and header_idx_docx is not None:
                inherited_keys = [_header_kind(c) for c in table_rows[header_idx_docx]]
                data_rows_docx = table_rows[header_idx_docx + 1:]
            else:
                data_rows_docx = table_rows
            for row_cells in data_rows_docx:
                census_tokens.extend(_extract_census_tokens("\n".join(row_cells)))

            for row in records:
                review_reason = row.get("__parser_review_reason__")
                if review_reason:
                    reasons.append(review_reason)
                    continue
                parsed = _door(row, 1, allow_unknown_status=True, source_tab="DOCX", row_index=row.get("__row_index__"))
                _append_door_reasons(reasons, parsed, "DOCX")
                doors.append(parsed)

        # P3-09: Recursively inspect nested tables so door/gap/remedial sub-tables are never dropped.
        for nested_tbl in nested_queue:
            nested_table_count += 1
            _process_docx_table(nested_tbl, source_label="DOCX nested table")

    for tag, child in _iter_docx_blocks(body, ns):
        if tag == "p":
            txt = _docx_element_text(child, ns, hidden_runs).strip()
            if txt:
                paragraphs.append(txt)
        elif tag == "tbl":
            _process_docx_table(child)

    if merged_detected:
        reasons.append("DOCX_MERGED_CELLS_DETECTED: merged table cells found; manual column-alignment verification required.")

    # P3-10: Quarantine hidden text runs, run prompt-injection check, and emit HARD HOLD.
    if hidden_runs:
        hidden_joined = " ".join(hidden_runs)
        if _INJECTION_RE.search(hidden_joined):
            security_flags.append("DOCX_HIDDEN_PROMPT_INJECTION")
        reasons.append(
            f"DOCX_HIDDEN_TEXT_DETECTED: {len(hidden_runs)} hidden/vanished/white/tiny text run(s) quarantined; manual review required."
        )

    # P3-12: Merge metadata from body text AND headers/footers.
    full_para_text = "\n".join(paragraphs)
    hf_combined = "\n".join(header_footer_texts)
    metadata = _extract_document_metadata(full_para_text)
    if hf_combined:
        hf_meta = _extract_document_metadata(hf_combined)
        for mk, mv in hf_meta.items():
            if mv and not metadata.get(mk):
                metadata[mk] = mv
    _apply_common_meta_and_note_checks(metadata, full_para_text, reasons, "DOCX body")

    # P3-08: Detect narrative / non-table door references outside extracted tables.
    extracted_ids = {str(d["door_id"]).strip().upper() for d in doors}
    narrative_ids = list(dict.fromkeys(_extract_census_tokens(full_para_text)))
    unreconciled_narrative = [
        nid for nid in narrative_ids
        if nid.upper() not in extracted_ids
        and not any(eid.startswith(f"{nid.upper()} (") for eid in extracted_ids)
    ]
    if unreconciled_narrative:
        reasons.append(
            f"DOCX_NARRATIVE_DOORS_UNRECONCILED: {len(unreconciled_narrative)} door reference(s) found in body paragraphs outside extracted tables ({unreconciled_narrative[:10]})."
        )

    if not doors:
        reasons.append("ZERO_DOORS_DIAGNOSTIC: no valid schedule tables found in DOCX.")

    # P3-12: Handle embedded media (decorative logos / evidence photos vs image-only documents).
    if media_entries:
        if doors:
            advisory_warnings.append(
                f"DOCX_DECORATIVE_MEDIA_PRESENT: {len(media_entries)} embedded media/image file(s) present alongside extracted schedule tables."
            )
        else:
            reasons.append(
                f"DOCX_IMAGE_ONLY_OR_UNPARSED_MEDIA: {len(media_entries)} embedded image(s) present with zero extracted doors; manual review required."
            )

    if nested_table_count:
        advisory_warnings.append(
            f"DOCX_NESTED_TABLES_INSPECTED: {nested_table_count} nested sub-table(s) recursively inspected."
        )

    unique_census = list(dict.fromkeys(census_tokens))
    independent_total = len(unique_census) if unique_census else (len({d["door_id"] for d in doors}) if doors else None)
    if unique_census and len(unique_census) > len({d["door_id"] for d in doors}):
        reasons.append(
            f"HOLD_EXTRACTION_INCOMPLETE: independent census found {len(unique_census)} unique Door IDs vs {len({d['door_id'] for d in doors})} extracted."
        )
    hold = bool(reasons or not doors)
    return metadata | {
        "doors": doors,
        "_parser": "docx-deterministic",
        "_review_reasons": list(dict.fromkeys(reasons)),
        "advisory_warnings": list(dict.fromkeys(advisory_warnings)),
        "_security_flags": list(dict.fromkeys(security_flags)),
        "census": {"independent_total": independent_total},
        "needs_review": hold,
        "release_state": "HOLD_TIER_B_MANUAL" if hold else "READY",
        "quote_blocked": hold or not doors,
    }


def parse_source_bytes(data: bytes, extension: str) -> dict[str, Any]:
    ext = (extension or "").lower().lstrip(".")
    if ext == "xls":
        raise ValueError("UnsupportedBinaryXLSError: Legacy binary .xls files are not supported; please re-save as .xlsx or .csv.")
    if ext not in SUPPORTED_SURVEY_FORMATS:
        allowed = ", ".join(fmt.upper() for fmt in SUPPORTED_SURVEY_FORMATS)
        raise ValueError(f"Unsupported survey format '.{ext}'; expected one of: {allowed}")
    if ext == "pdf":
        return parse_pdf_bytes(data)
    if ext == "csv":
        return parse_csv_bytes(data)
    if ext in {"xlsx", "xlsm"}:
        return parse_xlsx_bytes(data)
    return parse_docx_bytes(data)

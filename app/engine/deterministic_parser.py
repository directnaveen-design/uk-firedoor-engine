"""Deterministic, no-network parser for contractor-supplied schedules and digital survey PDFs.

This module deliberately extracts observed fields only. It never assigns a catalogue SKU,
quantity, dimension, labour duration, priority or commercial rate.
"""
from __future__ import annotations

import csv
import io
import math
import re
from typing import Any

from openpyxl import load_workbook

_DOOR_ID = re.compile(r"^[A-Z]{1,8}[-_ ]?\d{1,5}(?:[/_-][A-Z0-9]+)?$", re.I)
_STATUS = {
    "pass": "pass", "passed": "pass", "compliant": "pass",
    "fail": "fail", "failed": "fail", "defect": "fail",
    "no access": "no_access", "no_access": "no_access", "no-access": "no_access",
    "not inspected": "not_inspected", "not_inspected": "not_inspected", "not-inspected": "not_inspected",
    "excluded": "excluded", "on hold": "excluded", "hold": "excluded", "quarantined": "excluded",
}


def _norm_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _first(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _status(value: Any) -> str:
    raw = re.sub(r"\s+", " ", str(value or "").strip().lower())
    key = _STATUS.get(raw)
    if key:
        return key
    key = _STATUS.get(raw.replace("_", " "))
    return key or "unknown"


def _door(record: dict[str, Any], page: int | None = None) -> dict[str, Any]:
    door_id = str(_first(record, "door_id", "door_reference", "door_ref", "door_number", "id") or "").strip()
    location = str(_first(record, "location", "floor_room", "floor_and_room", "floor_location") or "").strip()
    if not location:
        floor = str(_first(record, "floor", "level") or "").strip()
        room = str(_first(record, "room", "room_name", "area") or "").strip()
        location = " - ".join(part for part in (floor, room) if part)
    findings = str(_first(record, "findings", "observation", "observations", "recorded_observation", "recorded_observations", "defect", "notes") or "").strip()
    status = _status(_first(record, "status", "door_status", "inspection_status"))
    if status == "unknown":
        raise ValueError(f"Unsupported or missing inspection status for door {door_id or '[unknown]'}; manual review required.")
    hold_text = f"{findings} {record.get('required_works') or ''}".lower()
    if re.search(r"\b(asbestos|acm|aib|suspect material|quarantine|do not disturb)\b", hold_text):
        status = "excluded"
    required = str(_first(record, "required_works", "remedial_action", "recommended_action") or "").strip()
    if status == "fail" and not required:
        required = "Indicative action — specification not supplied"
    priority = _first(record, "priority_text", "priority")
    time_value = _first(record, "est_time_minutes", "labour_minutes", "estimated_minutes")
    try:
        minutes = int(time_value) if time_value is not None and str(time_value).strip() else None
        if minutes is not None and (minutes < 0 or minutes > 10080):
            minutes = None
    except (TypeError, ValueError):
        minutes = None
    return {
        "door_id": door_id,
        "floor": location or None,
        "location": location or None,
        "rating": str(_first(record, "rating", "fire_rating", "doorset_rating") or "").strip() or None,
        "status": status,
        "findings": findings or "",
        "required_works": required or ("No remedial scope recorded" if status in {"pass", "no_access", "not_inspected", "excluded"} else "Indicative action — specification not supplied"),
        "priority_text": str(priority).strip() if priority is not None and str(priority).strip() else None,
        "est_time_minutes": minutes,
        "client_supplied": False,
        "materials": [],
        "page": page or 1,
    }


def parse_pdf_bytes(data: bytes, page_offset: int = 0) -> dict[str, Any]:
    """Parse a selectable digital tabular PDF; retain full x-range, suppress rotated watermarks."""
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - exercised in packaging tests
        raise RuntimeError("pdfplumber is required for deterministic PDF extraction") from exc
    if not data or not data.startswith(b"%PDF-"):
        raise ValueError("Input is not a PDF")
    doors: list[dict[str, Any]] = []
    metadata: dict[str, Any] = {"end_client_name": None, "contractor_company": None, "site_name": None,
                                "site_address": None, "survey_date": None, "survey_standard": None,
                                "total_doors_declared": None}
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            def keep(obj: dict[str, Any]) -> bool:
                if obj.get("object_type") != "char":
                    return True
                matrix = obj.get("matrix") or (1, 0, 0, 1, 0, 0)
                angle = math.degrees(math.atan2(float(matrix[1]), float(matrix[0])))
                return abs(angle) < 12 or abs(angle) > 78

            clean_page = page.filter(keep)
            words = clean_page.extract_words(x_tolerance=2, y_tolerance=2, keep_blank_chars=False, use_text_flow=False)
            lines: list[list[dict[str, Any]]] = []
            for word in sorted(words, key=lambda item: (item["top"], item["x0"])):
                if not lines or abs(word["top"] - sum(item["top"] for item in lines[-1]) / len(lines[-1])) > 2.4:
                    lines.append([word])
                else:
                    lines[-1].append(word)
            plain_lines: list[str] = []
            line_texts: list[tuple[float, str]] = []
            for line in lines:
                line = sorted(line, key=lambda item: item["x0"])
                text_line = " ".join(str(item["text"]) for item in line)
                plain_lines.append(text_line)
                line_texts.append((sum(item["top"] for item in line) / len(line), text_line))
            header_top = next((top for top, text_line in line_texts
                               if "door" in text_line.lower() and "id" in text_line.lower()
                               and "location" in text_line.lower()), None)
            boundary_top = next((top for top, text_line in line_texts
                                 if header_top is not None and top > header_top
                                 and re.search(r"\b(additional information|expected safe handling|end of survey)\b", text_line, re.I)),
                                float(page.height) - 20)
            row_lines: list[tuple[float, list[dict[str, Any]]]] = []
            for line in lines:
                line = sorted(line, key=lambda item: item["x0"])
                top = sum(item["top"] for item in line) / len(line)
                if header_top is not None and not (header_top + 4 < top < boundary_top):
                    continue
                if any(_DOOR_ID.fullmatch(str(item["text"]).strip()) for item in line if item["x0"] < 82):
                    row_lines.append((top, line))
            for _top, line in row_lines:
                by_col = {
                    "door_id": [item for item in line if item["x0"] < 82],
                    "location": [item for item in line if 82 <= item["x0"] < 181],
                    "rating": [item for item in line if 181 <= item["x0"] < 230],
                    "status": [item for item in line if 230 <= item["x0"] < 298],
                    "findings": [item for item in line if item["x0"] >= 298],
                }
                source = {key: " ".join(str(item["text"]) for item in sorted(values, key=lambda item: item["x0"]))
                          for key, values in by_col.items()}
                doors.append(_door(source, page_no + page_offset))
            if page_no == 1 and page_offset == 0:
                all_text = "\n".join(plain_lines)
                for key, pattern in {
                    "site_name": r"Project:\s*(.+)",
                    "site_address": r"Site:\s*(.+)",
                    "end_client_name": r"Client:\s*(.+)",
                    "survey_date": r"Survey date:\s*(.+)",
                }.items():
                    match = re.search(pattern, all_text, re.I)
                    if match:
                        metadata[key] = match.group(1).strip()
                count_match = re.search(r"Total door records:\s*(\d+)", all_text, re.I)
                if count_match:
                    metadata["total_doors_declared"] = int(count_match.group(1))
                std_match = re.search(r"BS\s*8214\s*:\s*20\d{2}", all_text, re.I)
                if std_match:
                    metadata["survey_standard"] = re.sub(r"\s+", "", std_match.group(0))
    if not doors:
        raise ValueError("No selectable door schedule rows found; scanned/unsupported PDF requires manual review")
    return metadata | {"doors": doors, "_parser": "pdfplumber-deterministic", "_review_reasons": []}


def parse_csv_bytes(data: bytes) -> dict[str, Any]:
    decoded = data.decode("utf-8-sig")
    try:
        dialect = csv.Sniffer().sniff(decoded[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(decoded), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError("CSV is missing a header row")
    doors = []
    for row in reader:
        normalized = {_norm_header(key): value for key, value in row.items() if key is not None}
        if any(normalized.values()):
            doors.append(_door(normalized))
    if not doors:
        raise ValueError("CSV contains no door records")
    return {"doors": doors, "total_doors_declared": len(doors), "_parser": "csv-deterministic", "_review_reasons": []}


def parse_xlsx_bytes(data: bytes) -> dict[str, Any]:
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = book.active
        rows = sheet.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            raise ValueError("XLSX is missing a header row")
        keys = [_norm_header(value) for value in header]
        doors = []
        for values in rows:
            normalized = {keys[index]: values[index] for index in range(min(len(keys), len(values))) if keys[index]}
            if any(value is not None and str(value).strip() for value in normalized.values()):
                doors.append(_door(normalized))
        if not doors:
            raise ValueError("XLSX contains no door records")
        return {"doors": doors, "total_doors_declared": len(doors), "_parser": "xlsx-deterministic", "_review_reasons": []}
    finally:
        book.close()


def parse_source_bytes(data: bytes, extension: str) -> dict[str, Any]:
    ext = extension.lower().lstrip(".")
    if ext == "pdf":
        return parse_pdf_bytes(data)
    if ext == "csv":
        return parse_csv_bytes(data)
    if ext in {"xlsx", "xlsm"}:
        return parse_xlsx_bytes(data)
    raise ValueError("Unsupported survey format; expected PDF, CSV or XLSX")

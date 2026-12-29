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

_DOOR_ID = re.compile(r"^(?:[A-Z]{1,8}[-_ ]?\d{1,5}(?:[/_-][A-Z0-9]+)?|[A-Z]{1,8}(?:[-_][A-Z0-9]{1,8}){2,3})$", re.I)
_BLOCKED_DOOR_REF = re.compile(r"^(?:PH-|MAT-|SIM-|TEST-|FDEST-|R(?:0[1-9]|[1-9]\d)(?:[-_/]|$)|C-0[12](?:[-_/]|$))", re.I)
_STATUS = {
    "pass": "pass", "passed": "pass", "compliant": "pass",
    "fail": "fail", "failed": "fail", "defect": "fail",
    "no access": "no_access", "no_access": "no_access", "no-access": "no_access",
    "not inspected": "not_inspected", "not_inspected": "not_inspected", "not-inspected": "not_inspected",
    "excluded": "excluded", "on hold": "excluded", "hold": "excluded", "quarantined": "excluded",
}


def _clean_text(value: Any) -> str:
    text = str(value or "").replace(chr(0xF0B7), "•").replace(chr(0xF0A7), "•")
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    text = text.replace("•", "; ")
    return re.sub(r"\s+", " ", text).strip(" ;")


def _norm_header(value: Any) -> str:
    raw = str(value or "").strip().lower()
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


def has_pass_status_defect_contradiction(*values: Any) -> bool:
    """Detect substantive defects or measured out-of-tolerance gaps in PASS notes only."""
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
    measurement_patterns = (
        re.compile(r"(?i)(?P<number>\d+(?:\.\d+)?)\s*mm\s*(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold)?\s*gap"),
        re.compile(r"(?i)(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold)\s*gap(?:\s*(?:of|=|:))?\s*(?P<number>\d+(?:\.\d+)?)\s*mm"),
        re.compile(r"(?i)gap\s*(?:of|=|:)?\s*(?P<number>\d+(?:\.\d+)?)\s*mm(?:\s*(?P<where>top|head|side|perimeter|meeting[- ]?stile|bottom|threshold))?"),
    )
    for pattern in measurement_patterns:
        for match in pattern.finditer(text):
            clause_start = max(
                text.rfind(mark, 0, match.start()) for mark in (";", ".", ",", "\\n")
            ) + 1
            clause_ends = [
                position for mark in (";", ".", ",", "\\n")
                if (position := text.find(mark, match.end())) >= 0
            ]
            clause = text[clause_start:min(clause_ends) if clause_ends else len(text)]
            if re.search(r"(?i)\\b(?:within\\s+(?:the\\s+)?tolerance|compliant|within\\s+specification)\\b", clause):
                continue
            try:
                measurement = float(match.group("number"))
            except (TypeError, ValueError):
                continue
            where = (match.groupdict().get("where") or "").lower()
            threshold = 10.0 if where in {"bottom", "threshold"} else 4.0
            if (measurement >= threshold) if threshold == 10.0 else (measurement > threshold):
                return True
    return False


def _status(value: Any) -> str:
    raw = re.sub(r"\s+", " ", str(value or "").strip().lower())
    key = _STATUS.get(raw)
    if key:
        return key
    key = _STATUS.get(raw.replace("_", " "))
    return key or "unknown"


def _status_column_value(value: Any) -> str:
    """Read a known leading status token from a coordinate column.

    PDF watermarks can overlap a table cell and append unrelated words to the
    extracted line. Only a recognised status at the start is accepted; an
    unknown leading value is preserved so _door still fails closed.
    """
    raw = re.sub(r"\s+", " ", str(value or "").strip())
    match = re.match(
        r"^(not\s+inspected|no\s+access|passed|pass|failed|fail|compliant|defect|excluded|on\s+hold|hold|quarantined)(?:\s|$|(?=[A-Z][a-z]))",
        raw,
        re.I,
    )
    return match.group(1) if match else raw


def _is_door_id(value: Any) -> bool:
    candidate = str(value or "").strip()
    return bool(candidate and not _BLOCKED_DOOR_REF.match(candidate) and _DOOR_ID.fullmatch(candidate))


def _explicit_action_quantity(action: str) -> int | None:
    """Return a quantity only when the action states one unambiguous item count."""
    text = str(action or "")
    candidates = []
    # Explicit parenthetical counts: (1 set), (3 units), (1 doorset).
    for match in re.finditer(r"\(\s*(\d+)\s+(?:sets?|units?|doorsets?)\s*\)", text, re.I):
        candidates.append(int(match.group(1)))
    # Explicit item multiplier: 3x hinges. Requiring whitespace after x avoids
    # interpreting dimensions such as 15x4mm as quantities.
    for match in re.finditer(r"\b(\d+)\s*x\s+(?=[A-Za-z])", text, re.I):
        candidates.append(int(match.group(1)))
    if not candidates or any(value <= 0 for value in candidates):
        return None
    return candidates[0] if len(set(candidates)) == 1 else None


def _door(record: dict[str, Any], page: int | None = None) -> dict[str, Any]:
    door_id = str(_first(record, "door_id", "door_reference", "door_ref", "door_number", "door_no", "id") or "").strip().upper()
    if not _is_door_id(door_id):
        raise ValueError(f"Unsupported or blocked door reference {door_id or '[unknown]'}; manual review required.")
    location = str(_first(record, "location", "floor_room", "floor_and_room", "floor_location") or "").strip()
    if not location:
        floor = str(_first(record, "floor", "level") or "").strip()
        room = str(_first(record, "room", "room_name", "area") or "").strip()
        location = " - ".join(part for part in (floor, room) if part)
    findings = _clean_text(_first(record, "findings", "observation", "observations", "recorded_observation", "recorded_observations", "defects_remedials", "defects_and_remedials", "defect_remedial", "defect", "surveyor_notes", "inspector_notes", "site_notes", "notes"))
    status = _status(_first(record, "status", "door_status", "inspection_status", "survey_status", "outcome", "result"))
    if status == "unknown":
        raise ValueError(f"Unsupported or missing inspection status for door {door_id}; manual review required.")
    proposed_action = _clean_text(_first(record, "proposed_action", "required_works", "required_action", "remedial_action", "recommended_action", "defects_remedials", "defects_and_remedials", "defect_remedial", "surveyor_notes", "inspector_notes", "site_notes"))
    pass_contradiction = status == "pass" and has_pass_status_defect_contradiction(
        findings, proposed_action,
        record.get("notes"), record.get("surveyor_notes"), record.get("inspector_notes"), record.get("site_notes"),
    )
    if pass_contradiction:
        status = "fail"
    required = proposed_action
    hold_text = f"{findings} {required}".lower()
    if re.search(r"\b(asbestos|acm|aib|suspect material|quarantine|do not disturb)\b", hold_text):
        status = "excluded"
    priority = _first(record, "priority_text", "priority")
    time_value = _first(record, "est_time_minutes", "labour_minutes", "estimated_minutes")
    try:
        minutes = int(time_value) if time_value is not None and str(time_value).strip() else None
        if minutes is not None and (minutes < 0 or minutes > 10080):
            minutes = None
    except (TypeError, ValueError):
        minutes = None
    materials = []
    if status == "fail" and proposed_action:
        materials = [{
            "part_code": "UNMAPPED",
            "part_needed": proposed_action,
            "custom_description": proposed_action,
            "qty": _explicit_action_quantity(proposed_action),
        }]
    return {
        "door_id": door_id, "floor": location or None, "location": location or None,
        "rating": (str(_first(record, "rating", "fire_rating", "doorset_rating") or "").strip().upper() or None) if any(key in record for key in ("rating", "fire_rating", "doorset_rating")) else (str(_first(record, "door_type") or "").strip().upper() if re.fullmatch(r"FD(?:30S?|60S?|90|120)", str(_first(record, "door_type") or "").strip(), re.I) else None),
        "status": status, "findings": findings, "proposed_action": proposed_action or None,
        "_review_reason": "PASS_STATUS_DEFECT_CONTRADICTION" if pass_contradiction else None,
        "required_works": required or ("No remedial scope recorded" if status in {"pass", "no_access", "not_inspected", "excluded"} else "Indicative action — specification not supplied"),
        "priority_text": str(priority).strip() if priority is not None and str(priority).strip() else None,
        "est_time_minutes": minutes, "client_supplied": False, "materials": materials, "page": page or 1,
    }


_DOOR_HEADERS = {"door_id", "door_ref", "door_reference", "door_no", "door_number"}
_STATUS_HEADERS = {"status", "inspection_status", "survey_status", "outcome", "result"}


def _header_kind(value: Any) -> str:
    key = _norm_header(value)
    aliases = {
        "door_id": "door_id", "door_ref": "door_ref", "door_reference": "door_reference",
        "door_no": "door_no", "door_number": "door_number", "status": "status",
        "inspection_status": "inspection_status", "survey_status": "survey_status",
        "outcome": "outcome", "result": "result", "required_action": "required_action",
        "required_works": "required_works", "remedial_action": "remedial_action",
        "recommended_action": "recommended_action", "proposed_action": "proposed_action",
        "location": "location", "floor": "floor", "room": "room",
        "rating": "rating", "fire_rating": "fire_rating", "findings": "findings",
        "observation": "observation", "observations": "observations", "defect": "defect",
        "notes": "notes", "surveyor_notes": "surveyor_notes", "inspector_notes": "inspector_notes", "site_notes": "site_notes", "defects_remedials": "defects_remedials", "defects_and_remedials": "defects_and_remedials", "defect_remedial": "defect_remedial", "priority": "priority", "priority_text": "priority_text",
        "est_time_minutes": "est_time_minutes", "labour_minutes": "labour_minutes",
        "quantity": "quantity", "qty": "qty",
        "level_location": "location", "observation_finding": "observation",
        "proposed_contractor_action": "proposed_action",
        "door_type_marking": "door_type", "door_type": "door_type", "size_as_recorded": "size_recorded",
    }
    if key in aliases:
        return aliases[key]
    # Watermarks and narrow PDF columns can split or append characters in a header.
    compact = key.replace("_", "")
    for prefix in ("door_id", "door_ref", "door_reference", "door_no", "door_number",
                   "status", "inspection_status", "survey_status", "outcome", "result"):
        if compact.startswith(prefix.replace("_", "")):
            return aliases.get(prefix, prefix)
    return key


def _is_schedule_header(cells: list[Any]) -> bool:
    keys = {_header_kind(cell) for cell in cells}
    return bool(keys & _DOOR_HEADERS) and bool(keys & _STATUS_HEADERS)


def _door_ids_in_cell(value: Any) -> list[str]:
    """Return only complete, allowed Door IDs from a possibly stacked cell."""
    found = []
    for line in str(value or "").splitlines():
        candidate = line.strip().strip("|")
        if _is_door_id(candidate) and candidate not in found:
            found.append(candidate)
    return found


def _within_one_edit(left: str, right: str) -> bool:
    """True only when strings differ by one insertion, deletion, or substitution."""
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
    """Bounded edit-distance check used only to retain wrapped cell fragments."""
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
    """Extract status tokens, tolerating wrapped text and one watermark-inserted character."""
    known = {
        "NOTINSPECTED": "not inspected", "NOACCESS": "no access",
        "PASSED": "passed", "PASS": "pass", "FAILED": "failed", "FAIL": "fail",
        "COMPLIANT": "compliant", "DEFECT": "defect", "EXCLUDED": "excluded",
        "ONHOLD": "on hold", "HOLD": "hold", "QUARANTINED": "quarantined",
    }
    found = []
    pending = ""
    for line in str(value or "").splitlines():
        compact = re.sub(r"[^A-Z]", "", line.upper())
        if not compact:
            continue
        exact = [(token, label) for token, label in known.items() if token in compact]
        if exact:
            longest = max(len(token) for token, _label in exact)
            found.append(next(label for token, label in exact if len(token) == longest))
            pending = ""
            continue
        candidate = pending + compact
        near = [label for token, label in known.items() if _within_one_edit(candidate, token)]
        if len(near) == 1:
            found.append(near[0])
            pending = ""
        elif any(
            token.startswith(candidate) or _within_two_edits(candidate, token)
            for token in known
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


def _table_records(table: list[list[Any]], inherited_keys: list[str] | None = None) -> list[dict[str, Any]] | None:
    if not table:
        return None
    keys = None
    start_index = 0
    for header_index, header in enumerate(table[:5]):
        if _is_schedule_header(header):
            keys = [_header_kind(cell) for cell in header]
            start_index = header_index + 1
            break
    if keys is None and inherited_keys and table and len(table[0]) >= len(inherited_keys):
        keys = inherited_keys
    if keys is not None:
        records = []
        for values in table[start_index:]:
            if not values or not any(v is not None and str(v).strip() for v in values):
                continue
            text_fields = {"findings", "observation", "observations", "recorded_observation", "recorded_observations", "required_works", "required_action", "remedial_action", "recommended_action", "proposed_action", "notes", "defect"}
            row = {keys[i]: (_normalise_pdf_cell(values[i]) if keys[i] in text_fields else values[i]) for i in range(min(len(keys), len(values))) if keys[i]}
            id_key = next((key for key in ("door_id", "door_ref", "door_reference", "door_no", "door_number") if row.get(key)), None)
            if not id_key:
                continue
            door_ids = _door_ids_in_cell(row[id_key])
            if not door_ids:
                continue
            status_key = next((key for key in ("status", "inspection_status", "survey_status", "outcome", "result") if key in row), None)
            raw_status = row.get(status_key) if status_key else None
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
                    expanded[status_key] = status_tokens[index]
                    records.append(expanded)
            else:
                if status_key and len(status_tokens) == 1:
                    row[status_key] = status_tokens[0]
                records.append(row)
        return records
    return None

def parse_pdf_bytes(data: bytes, page_offset: int = 0) -> dict[str, Any]:
    """Parse only explicitly headed Door Schedules; scanned/image pages fail closed to HOLD."""
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("pdfplumber is required for deterministic PDF extraction") from exc
    if not data or not data.startswith(b"%PDF-"):
        raise ValueError("Input is not a PDF")
    doors: list[dict[str, Any]] = []
    reasons: list[str] = []
    scanned_pages = 0
    schedule_marker_pages = 0
    schedule_header_pages = 0
    rejected_schedule_rows = 0
    inherited_schedule_keys: list[str] | None = None
    metadata: dict[str, Any] = {"end_client_name": None, "contractor_company": None, "site_name": None,
        "site_address": None, "survey_date": None, "survey_standard": None, "total_doors_declared": None}
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text() or ""
            if re.search(r"\b(?:door[- ]by[- ]door\s+schedule|door\s+schedule)\b", page_text, re.I):
                schedule_marker_pages += 1
            if re.search(r"\baddendum\s+[A-Z0-9-]+", page_text, re.I):
                reasons.append(f"Revision addendum detected on page {page_no}; manual reconciliation required.")
            if re.search(r"\b(conflicting|contradictory|supersedes|superseded|amended dimension|tally discrepancy)\b", page_text, re.I):
                reasons.append(f"Potential conflicting survey notes on page {page_no}; manual reconciliation required.")
            page_area = max(float(page.width) * float(page.height), 1.0)
            large_image = any(
                float(img.get("width", 0)) * float(img.get("height", 0)) >= page_area * 0.30
                for img in (page.images or [])
            )
            if large_image or (len(page_text.strip()) < 40 and not page.extract_tables()):
                scanned_pages += 1
                reasons.append(f"Image/scanned content detected on page {page_no}; manual review required.")
            try:
                tables = page.extract_tables() or []
            except Exception:
                tables = []
                reasons.append(f"Table extraction uncertain on page {page_no}; manual review required.")
            page_has_schedule_header = False
            for table in tables:
                has_header = any(_is_schedule_header(row) for row in table[:5])
                records = _table_records(table, inherited_schedule_keys)
                if records is None:
                    continue
                page_has_schedule_header = True
                if has_header:
                    header_row = next(row for row in table[:5] if _is_schedule_header(row))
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
                    # A genuine single-door schedule row with an invalid status remains fatal.
                    parsed_door = _door(row, page_no + page_offset)
                    if parsed_door.get("_review_reason"):
                        reasons.append(f"{parsed_door['_review_reason']}: substantive defect/notes text on PASS door; manual review required.")
                    doors.append(parsed_door)
            # Never let a coordinate heuristic override an explicitly detected but
            # ambiguous table schedule. Use it only when this page has no table header.
            if not page_has_schedule_header and page_text:
                words = page.extract_words(x_tolerance=2, y_tolerance=2, keep_blank_chars=False)
                bands: list[list[dict[str, Any]]] = []
                for word in sorted(words, key=lambda item: (item["top"], item["x0"])):
                    if not bands or abs(word["top"] - sum(w["top"] for w in bands[-1]) / len(bands[-1])) > 2.4:
                        bands.append([word])
                    else:
                        bands[-1].append(word)
                header_top = None
                for band in bands:
                    line_text = " ".join(w["text"] for w in band)
                    if re.search(r"\bdoor\s+(?:id|ref|no)\b", line_text, re.I) and re.search(
                        r"\b(?:status|inspection\s+status|survey\s+status|outcome|result)\b", line_text, re.I
                    ):
                        header_top = sum(w["top"] for w in band) / len(band)
                        break
                if header_top is not None:
                    for band in bands:
                        top = sum(w["top"] for w in band) / len(band)
                        if top <= header_top + 4:
                            continue
                        line = sorted(band, key=lambda item: item["x0"])
                        door_id = next((w["text"] for w in line if w["x0"] < 82 and _is_door_id(w["text"])), None)
                        if not door_id:
                            continue
                        status_words = [w for w in line if 220 <= w["x0"] < 270]
                        status = " ".join(w["text"] for w in status_words)
                        location = " ".join(w["text"] for w in line if 82 <= w["x0"] < 181)
                        rating = " ".join(w["text"] for w in line if 181 <= w["x0"] < 230)
                        findings = " ".join(w["text"] for w in line if w["x0"] >= 298)
                        doors.append(_door({
                            "door_id": door_id, "location": location, "rating": rating,
                            "status": _status_column_value(status), "findings": findings,
                        }, page_no + page_offset))
            if page_no == 1 and page_offset == 0:
                for key, pattern in {
                    "site_name": r"Project:\s*(.*?)(?=\s+(?:Site:|Client(?:\s*/\s*End[- ]User)?:|Survey date:|Total door records:|Door Schedule|Door ID)|$)",
                    "site_address": r"Site:\s*(.*?)(?=\s+(?:Client(?:\s*/\s*End[- ]User)?:|Survey date:|Total door records:|Door Schedule|Door ID)|$)",
                    "end_client_name": r"(?:Client\s*/\s*End[- ]User|Client):\s*(.*?)(?=\s+(?:Survey date:|Total door records:|Door Schedule|Door ID)|$)",
                    "survey_date": r"Survey date:\s*(.*?)(?=\s+(?:Total door records:|Door Schedule|Door ID)|$)",
                }.items():
                    match = re.search(pattern, page_text, re.I | re.S)
                    if match:
                        metadata[key] = re.sub(r"\s+", " ", re.sub(r"^\s*(?:\[TEST\]\s*)?[-.:–—]*\s*", "", match.group(1).strip()))
                count_match = re.search(r"Total door records:\s*(\d+)", page_text, re.I)
                if count_match:
                    metadata["total_doors_declared"] = int(count_match.group(1))
                std_match = re.search(r"BS\s*8214\s*(?::\s*20\d{2}|/\s*BS\s*9999)", page_text, re.I)
                if std_match:
                    metadata["survey_standard"] = re.sub(r"\s+", "", std_match.group(0))
    if not doors:
        reasons.append(
            "ZERO_DOORS_DIAGNOSTIC: no valid records extracted; "
            f"schedule_header_pages={schedule_header_pages}; "
            f"schedule_marker_pages={schedule_marker_pages}; "
            f"scanned_pages={scanned_pages}; rejected_schedule_rows={rejected_schedule_rows}."
        )
        if not scanned_pages:
            reasons.append("No confirmed Door Schedule rows were extracted; manual review required.")
    hold = bool(reasons or scanned_pages or not doors)
    return metadata | {
        "doors": doors, "_parser": "pdfplumber-deterministic",
        "_review_reasons": reasons, "scanned_pages": scanned_pages,
        "needs_review": hold, "release_state": "HOLD_TIER_B_MANUAL" if hold else "READY",
        "quote_blocked": hold or not doors,
    }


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

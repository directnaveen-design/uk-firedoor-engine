"""Standalone deterministic reconciliation gate for survey-to-tender outputs.

The gate has no model/provider dependency. Financial inputs use the canonical
Decimal kernel in :mod:`app.engine.money`; all report data is deterministic and
canonically hashed so callers can persist and re-verify the exact decision.

Financial contract
------------------
``financial_inputs`` contains ``lines`` (each with ``line_id``, ``door_id``,
``quantity``, ``unit_rate`` and optional ``leaf_multiplier``/``markup_rate``),
``prelims_gbp`` and ``vat_rate``. ``financial_outputs`` must contain
``line_totals`` and ``door_subtotals`` mappings plus ``prelims_gbp``,
``job_subtotal_gbp``, ``vat_total_gbp`` and ``grand_total_gbp``. All values must
be Decimal-safe (Decimal, integer or decimal string); binary floats are rejected.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping

from app.engine.money import ZERO, assert_no_floats, decimal_value, line_total, q2

INVARIANTS = (
    "STRICT_DOOR_CENSUS_AND_COMPOSITE_IDENTITY_CONSERVATION",
    "ZERO_PENNY_FINANCIAL_CONSERVATION",
    "COMPLIANCE_AND_COMMERCIAL_LOGIC_CONSISTENCY",
    "MANDATORY_EVIDENCE_PROVENANCE_ANCHOR",
    "SIGNED_UNBYPASSABLE_GATE_REPORT",
)


class ReconciliationGateError(RuntimeError):
    """Raised when a reconciliation report cannot authorize downstream release."""


@dataclass(frozen=True)
class ReconciliationReport:
    passed: bool
    invariants_checked: tuple[str, ...]
    blocking_failures: tuple[str, ...]
    census_summary: dict[str, Any]
    financial_summary: dict[str, Any]
    failure_details: tuple[dict[str, Any], ...]
    reconciliation_hash: str


def _normalise_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch) not in {"Cf", "Mn"})


def normalize_block(value: Any) -> str:
    token = _normalise_text(value)
    token = re.sub(r"\b(?:building|block)\b", "", token)
    token = re.sub(r"[^a-z0-9]+", "", token)
    return token or "unspecified-block"


def normalize_floor(value: Any) -> str:
    token = _normalise_text(value).strip()
    token = re.sub(r"\b(?:floor|level|fl|lvl)\b", "", token)
    token = re.sub(r"\s+", "", token)
    token = re.sub(r"[^a-z0-9]+", "", token)
    aliases = {
        "gf": "ground",
        "groundfloor": "ground",
        "groundlevel": "ground",
        "mezzaninefloor": "mezzanine",
        "b": "basement",
        "basementfloor": "basement",
    }
    return aliases.get(token, token or "unspecified-floor")


def normalize_door_id(value: Any) -> str:
    token = unicodedata.normalize("NFKC", str(value or "")).upper().strip()
    token = re.sub(r"^DOOR[\s\-_/]*", "D", token)
    token = re.sub(r"[^A-Z0-9]+", "", token)
    return token


def normalize_access_status(value: Any) -> str | None:
    """Canonicalise access outcomes without defaulting unknown values to PASS."""
    token = re.sub(r"[^A-Z0-9]+", "_", str(value or "").strip().upper()).strip("_")
    if token in {
        "NO_ACCESS", "NOACCESS", "LOCKED", "TENANT_REFUSED", "TENANTREFUSED",
        "REFUSED_ACCESS", "UNABLE_TO_ACCESS", "ACCESS_DENIED", "NOT_ACCESSIBLE",
    }:
        return "NO_ACCESS"
    if token in {"NOT_INSPECTED", "NOTINSPECTED", "NOT_CHECKED", "NOT_SURVEYED"}:
        return "NOT_INSPECTED"
    return None


def _door_identity(record: Mapping[str, Any]) -> tuple[str, str, str]:
    block = record.get("building_or_block", record.get("block", record.get("building", record.get("building_name"))))
    floor = record.get("floor_or_location", record.get("floor", record.get("location")))
    door_id = record.get("door_id", record.get("door_uid", record.get("id")))
    return normalize_block(block), normalize_floor(floor), normalize_door_id(door_id)


def _identity_text(identity: tuple[str, str, str]) -> str:
    return "|".join(identity)


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _anchored(record: Mapping[str, Any]) -> bool:
    return all(_has_text(record.get(field)) for field in ("source_file", "page_or_row_ref", "raw_source_snippet"))


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=lambda item: str(item))}
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported value in reconciliation digest: {type(value).__name__}")


def _digest_payload(
    passed: bool,
    invariants_checked: Iterable[str],
    blocking_failures: Iterable[str],
    census_summary: Mapping[str, Any],
    financial_summary: Mapping[str, Any],
) -> str:
    payload = {
        "passed": passed,
        "invariants_checked": list(invariants_checked),
        "blocking_failures": list(blocking_failures),
        "census_summary": _canonical(census_summary),
        "financial_summary": _canonical(financial_summary),
    }
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _add_failure(
    failures: list[str], details: list[dict[str, Any]], code: str, detail: Mapping[str, Any] | None = None
) -> None:
    label = f"HOLD: {code}"
    if label not in failures:
        failures.append(label)
        details.append({"code": code, **dict(detail or {})})


def _record_list(records: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    if records is None:
        return []
    if isinstance(records, (str, bytes, Mapping)):
        raise TypeError("Door and defect collections must be iterable collections of mappings")
    result = list(records)
    if any(not isinstance(item, Mapping) for item in result):
        raise TypeError("Every door and defect record must be a mapping")
    return result


def _check_identity_collection(
    records: list[Mapping[str, Any]], collection_name: str, failures: list[str], details: list[dict[str, Any]]
) -> tuple[set[tuple[str, str, str]], dict[tuple[str, str, str], Mapping[str, Any]]]:
    seen: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    duplicates: list[str] = []
    invalid_ids: list[str] = []
    for record in records:
        key = _door_identity(record)
        raw_id = str(record.get("door_id", record.get("door_uid", record.get("id", "")))).strip()
        if not key[2]:
            invalid_ids.append(raw_id or "<missing>")
            continue
        if key in seen:
            duplicates.append(_identity_text(key))
        else:
            seen[key] = record
    if duplicates or invalid_ids:
        _add_failure(
            failures, details, "DUPLICATE_OR_COLLIDING_DOOR_ID",
            {"collection": collection_name, "duplicate_composite_keys": sorted(set(duplicates)), "missing_or_invalid_ids": invalid_ids},
        )
    return set(seen), seen


def _amount(value: Any, field: str) -> Decimal:
    return q2(value, field)


def _get_output_amount(outputs: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in outputs:
            return outputs[key]
    return None


def _financial_reconciliation(
    financial_inputs: Mapping[str, Any] | None,
    financial_outputs: Mapping[str, Any] | None,
    failures: list[str],
    details: list[dict[str, Any]],
) -> dict[str, Any]:
    summary: dict[str, Any] = {"expected": {}, "actual": {}, "deltas": {}, "tolerance_gbp": "0.00"}
    if not isinstance(financial_inputs, Mapping) or not isinstance(financial_outputs, Mapping):
        _add_failure(failures, details, "FINANCIAL_RECONCILIATION_MISMATCH", {"error": "Financial input/output mappings are required"})
        summary["error"] = "Financial input/output mappings are required"
        return summary
    def reject_nested_floats(value: Any, path: str) -> None:
        if isinstance(value, float):
            raise TypeError(f"float forbidden in priced output at {path}")
        if isinstance(value, Mapping):
            for key, item in value.items():
                reject_nested_floats(item, f"{path}.{key}")
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                reject_nested_floats(item, f"{path}[{index}]")

    try:
        assert_no_floats(financial_inputs, "financial_inputs")
        assert_no_floats(financial_outputs, "financial_outputs")
        reject_nested_floats(financial_inputs, "financial_inputs")
        reject_nested_floats(financial_outputs, "financial_outputs")
    except TypeError as exc:
        _add_failure(failures, details, "FLOAT_FINANCIAL_VALUE_FORBIDDEN", {"error": str(exc)})
        summary["error"] = str(exc)
        return summary

    differences: list[dict[str, Any]] = []
    expected_line_totals: dict[str, Decimal] = {}
    expected_door_subtotals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    try:
        lines = financial_inputs.get("lines", [])
        if not isinstance(lines, list):
            raise ValueError("financial_inputs.lines must be a list")
        for index, item in enumerate(lines):
            if not isinstance(item, Mapping):
                raise ValueError(f"financial_inputs.lines[{index}] must be a mapping")
            line_id = str(item.get("line_id") or f"LINE-{index + 1}")
            if line_id in expected_line_totals:
                raise ValueError(f"Duplicate line_id: {line_id}")
            qty = item.get("quantity", item.get("qty"))
            rate = item.get("unit_rate", item.get("unit_rate_gbp"))
            computed = line_total(
                qty,
                rate,
                item.get("leaf_multiplier", "1"),
                item.get("markup_rate", "0"),
            )
            expected_line_totals[line_id] = computed
            door_key = _line_door_key(item) or "UNASSIGNED"
            expected_door_subtotals[door_key] += computed
        expected_door_subtotals = {
            key: q2(value, f"door_subtotal[{key}]") for key, value in expected_door_subtotals.items()
        }
        prelims = _amount(financial_inputs.get("prelims_gbp", financial_inputs.get("prelims", "0.00")), "prelims_gbp")
        vat_rate = decimal_value(financial_inputs.get("vat_rate", "0"), "vat_rate")
        if vat_rate > Decimal("1"):
            raise ValueError("vat_rate must be a decimal fraction in [0, 1]")
        line_sum = q2(sum(expected_line_totals.values(), ZERO), "line_sum")
        job_subtotal = q2(line_sum + prelims, "job_subtotal_gbp")
        vat_total = q2(job_subtotal * vat_rate, "vat_total_gbp")
        grand_total = q2(job_subtotal + vat_total, "grand_total_gbp")
        expected = {
            "line_totals": {key: format(value, ".2f") for key, value in expected_line_totals.items()},
            "door_subtotals": {key: format(value, ".2f") for key, value in expected_door_subtotals.items()},
            "prelims_gbp": format(prelims, ".2f"),
            "job_subtotal_gbp": format(job_subtotal, ".2f"),
            "vat_total_gbp": format(vat_total, ".2f"),
            "grand_total_gbp": format(grand_total, ".2f"),
        }
        summary["expected"] = expected

        actual_line_map = financial_outputs.get("line_totals")
        actual_door_map = financial_outputs.get("door_subtotals")
        if not isinstance(actual_line_map, Mapping):
            differences.append({"field": "line_totals", "expected": expected["line_totals"], "actual": actual_line_map})
            actual_line_map = {}
        if not isinstance(actual_door_map, Mapping):
            differences.append({"field": "door_subtotals", "expected": expected["door_subtotals"], "actual": actual_door_map})
            actual_door_map = {}

        actual_line_serial: dict[str, str] = {}
        for key, expected_value in expected_line_totals.items():
            if key not in actual_line_map:
                differences.append({"field": f"line_totals.{key}", "expected": format(expected_value, ".2f"), "actual": "<missing>"})
                continue
            actual_value = _amount(actual_line_map[key], f"line_totals.{key}")
            actual_line_serial[key] = format(actual_value, ".2f")
            if abs(expected_value - actual_value) != ZERO:
                differences.append({"field": f"line_totals.{key}", "expected": format(expected_value, ".2f"), "actual": format(actual_value, ".2f")})
        if set(actual_line_map) != set(expected_line_totals):
            extras = sorted(str(key) for key in set(actual_line_map) - set(expected_line_totals))
            if extras:
                differences.append({"field": "line_totals.extra", "expected": [], "actual": extras})

        actual_door_serial: dict[str, str] = {}
        for key, expected_value in expected_door_subtotals.items():
            if key not in actual_door_map:
                differences.append({"field": f"door_subtotals.{key}", "expected": format(expected_value, ".2f"), "actual": "<missing>"})
                continue
            actual_value = _amount(actual_door_map[key], f"door_subtotals.{key}")
            actual_door_serial[key] = format(actual_value, ".2f")
            if abs(expected_value - actual_value) != ZERO:
                differences.append({"field": f"door_subtotals.{key}", "expected": format(expected_value, ".2f"), "actual": format(actual_value, ".2f")})
        if set(actual_door_map) != set(expected_door_subtotals):
            extras = sorted(str(key) for key in set(actual_door_map) - set(expected_door_subtotals))
            if extras:
                differences.append({"field": "door_subtotals.extra", "expected": [], "actual": extras})

        expected_scalar = {
            "prelims_gbp": prelims,
            "job_subtotal_gbp": job_subtotal,
            "vat_total_gbp": vat_total,
            "grand_total_gbp": grand_total,
        }
        scalar_aliases = {
            "prelims_gbp": ("prelims_gbp", "prelims"),
            "job_subtotal_gbp": ("job_subtotal_gbp", "job_subtotal"),
            "vat_total_gbp": ("vat_total_gbp", "vat_total", "vat"),
            "grand_total_gbp": ("grand_total_gbp", "grand_total", "gross_total_gbp"),
        }
        actual_scalars: dict[str, str] = {}
        for field, expected_value in expected_scalar.items():
            raw_actual = _get_output_amount(financial_outputs, *scalar_aliases[field])
            if raw_actual is None:
                differences.append({"field": field, "expected": format(expected_value, ".2f"), "actual": "<missing>"})
                continue
            actual_value = _amount(raw_actual, field)
            actual_scalars[field] = format(actual_value, ".2f")
            if abs(expected_value - actual_value) != ZERO:
                differences.append({"field": field, "expected": format(expected_value, ".2f"), "actual": format(actual_value, ".2f")})
        summary["actual"] = {
            "line_totals": actual_line_serial,
            "door_subtotals": actual_door_serial,
            **actual_scalars,
        }
        summary["deltas"] = differences
    except (TypeError, ValueError, ArithmeticError) as exc:
        _add_failure(failures, details, "FINANCIAL_RECONCILIATION_MISMATCH", {"error": str(exc)})
        summary["error"] = str(exc)
        return summary

    if differences:
        _add_failure(
            failures, details, "FINANCIAL_RECONCILIATION_MISMATCH",
            {"expected": summary.get("expected", {}), "actual": summary.get("actual", {}), "deltas": differences},
        )
    return summary


def _has_actions(door: Mapping[str, Any]) -> bool:
    for field in ("remedial_actions", "actions", "required_works"):
        value = door.get(field)
        if isinstance(value, list) and value:
            return True
        if isinstance(value, str) and value.strip():
            return True
    return any(_has_text(door.get(field)) for field in ("remedial_action", "replacement_action", "proposed_work"))


def _has_hold_flags(door: Mapping[str, Any]) -> bool:
    flags = door.get("hold_flags")
    return bool(door.get("hold") or door.get("needs_review") or door.get("is_hold") or (isinstance(flags, (list, tuple, set)) and flags))


def _positive_amount(value: Any) -> bool:
    try:
        return decimal_value(value, "door_charge") > ZERO
    except (TypeError, ValueError):
        return False


def _line_door_key(line: Mapping[str, Any]) -> str:
    explicit = line.get("door_key")
    if explicit not in (None, ""):
        return str(explicit)
    has_location = any(
        line.get(field) not in (None, "")
        for field in ("building_or_block", "block", "building", "building_name", "floor_or_location", "floor", "location")
    )
    if has_location and line.get("door_id", line.get("door_uid", line.get("id"))) not in (None, ""):
        return _identity_text(_door_identity(line))
    return normalize_door_id(line.get("door_id", line.get("door_uid", line.get("id"))))


def _line_matches_door(line: Mapping[str, Any], door: Mapping[str, Any], duplicate_door_ids: set[str]) -> bool:
    door_identity = _door_identity(door)
    explicit_key = line.get("door_key")
    if explicit_key not in (None, ""):
        return str(explicit_key) == _identity_text(door_identity) or (
            str(explicit_key) == str(door.get("door_id", door.get("door_uid", "")))
            and door_identity[2] not in duplicate_door_ids
        )
    has_location = any(
        line.get(field) not in (None, "")
        for field in ("building_or_block", "block", "building", "building_name", "floor_or_location", "floor", "location")
    )
    if has_location:
        return _door_identity(line) == door_identity
    line_id = normalize_door_id(line.get("door_id", line.get("door_uid", line.get("id"))))
    return bool(line_id and line_id == door_identity[2] and line_id not in duplicate_door_ids)


def _defect_spans_chunk_boundary(defect: Mapping[str, Any]) -> bool:
    if any(defect.get(field) is True for field in ("chunk_boundary", "spans_chunk_boundary", "chunk_boundary_orphan")):
        return True
    start = defect.get("source_page_start", defect.get("page_start"))
    end = defect.get("source_page_end", defect.get("page_end"))
    if start not in (None, "") and end not in (None, ""):
        return str(start).strip() != str(end).strip()
    page_ref = str(defect.get("page_or_row_ref") or "")
    return bool(re.search(r"(?i)\b(?:pages?|pp?\.?)[\s:]*\d+\s*[-–—]\s*\d+\b", page_ref))


def _check_compliance(
    doors: list[Mapping[str, Any]],
    financial_inputs: Mapping[str, Any] | None,
    failures: list[str],
    details: list[dict[str, Any]],
) -> None:
    lines = financial_inputs.get("lines", []) if isinstance(financial_inputs, Mapping) else []
    safe_lines = [line for line in lines if isinstance(line, Mapping)] if isinstance(lines, list) else []
    door_id_counts = Counter(_door_identity(door)[2] for door in doors)
    duplicate_door_ids = {door_id for door_id, count in door_id_counts.items() if door_id and count > 1}
    for door in doors:
        raw_status = door.get("compliance_status", door.get("status"))
        token = re.sub(r"[^A-Z0-9]+", "_", str(raw_status or "").strip().upper()).strip("_")
        access_status = normalize_access_status(door.get("access_status")) or normalize_access_status(raw_status)
        if not token:
            _add_failure(failures, details, "AMBIGUOUS_DOOR_COMPLIANCE_STATUS", {"door_id": door.get("door_id"), "status": raw_status})
            continue
        if access_status == "NO_ACCESS" and token in {"PASS", "COMPLIANT"}:
            _add_failure(failures, details, "NO_ACCESS_INVALID_STATE", {"door_id": door.get("door_id"), "status": raw_status, "access_status": door.get("access_status")})
            continue
        if token in {"PASS", "COMPLIANT", "FAIL", "NON_COMPLIANT"}:
            status = "PASS" if token in {"PASS", "COMPLIANT"} else "FAIL"
        else:
            status = normalize_access_status(raw_status)
            if status is None and token == "EXCLUDED":
                status = "EXCLUDED"
            elif status is None:
                _add_failure(failures, details, "AMBIGUOUS_DOOR_COMPLIANCE_STATUS", {"door_id": door.get("door_id"), "status": raw_status})
                continue

        raw_id = str(door.get("door_id", door.get("door_uid", "")))
        linked_lines = [line for line in safe_lines if _line_matches_door(line, door, duplicate_door_ids)]
        positive_billable = False
        unverified_charge = bool(door.get("unverified_repair_charges"))
        for line in linked_lines:
            try:
                amount = line_total(
                    line.get("quantity", line.get("qty")),
                    line.get("unit_rate", line.get("unit_rate_gbp")),
                    line.get("leaf_multiplier", "1"),
                    line.get("markup_rate", "0"),
                )
            except (TypeError, ValueError, ArithmeticError):
                continue
            if line.get("billable") is True and amount > ZERO:
                positive_billable = True
                if line.get("verified") is not True:
                    unverified_charge = True
            if line.get("billable") is True and amount == ZERO:
                tag = str(line.get("pricing_treatment") or line.get("line_treatment") or "").upper()
                allowed_tags = {"INCLUDED_IN_PARENT", "SUPERSEDED_BY_FULL_REPLACEMENT"}
                if tag not in allowed_tags and line.get("allow_zero_rate") is not True:
                    _add_failure(failures, details, "ZERO_PRICE_BILLABLE_LINE", {"door_id": raw_id, "line_id": line.get("line_id")})
        for field in ("billable_amount_gbp", "billable_total_gbp", "remedial_total_gbp", "replacement_total_gbp"):
            if isinstance(door.get(field), float):
                _add_failure(failures, details, "FLOAT_FINANCIAL_VALUE_FORBIDDEN", {"door_id": raw_id, "field": field})
            if _positive_amount(door.get(field)):
                positive_billable = True
                if door.get("charges_verified") is not True:
                    unverified_charge = True
        if status == "PASS" and (positive_billable or _positive_amount(door.get("billable_amount_gbp"))):
            _add_failure(failures, details, "PASS_DOOR_HAS_BILLABLE_WORK", {"door_id": raw_id})
        if status == "FAIL" and not _has_actions(door) and not _has_hold_flags(door):
            _add_failure(failures, details, "FAIL_DOOR_MISSING_REMEDIAL_ACTION", {"door_id": raw_id})
        if status == "NO_ACCESS" and unverified_charge:
            _add_failure(failures, details, "NO_ACCESS_INVALID_STATE", {"door_id": raw_id, "reason": "unverified repair charge on inaccessible door"})


def run_reconciliation_gate(
    *,
    parsed_census_doors: Iterable[Mapping[str, Any]],
    priced_doors: Iterable[Mapping[str, Any]] | None = None,
    explicit_no_access_doors: Iterable[Mapping[str, Any]] | None = None,
    explicit_excluded_doors: Iterable[Mapping[str, Any]] | None = None,
    output_doors: Iterable[Mapping[str, Any]] | None = None,
    defects: Iterable[Mapping[str, Any]] | None = None,
    financial_inputs: Mapping[str, Any] | None = None,
    financial_outputs: Mapping[str, Any] | None = None,
) -> ReconciliationReport:
    """Run all deterministic census, financial, compliance and provenance checks.

    Collections contain dictionaries/mappings. Every door and defect must carry
    ``source_file``, ``page_or_row_ref`` and ``raw_source_snippet``. Composite
    identity is building/block + floor/location + canonical door ID.
    """
    failures: list[str] = []
    details: list[dict[str, Any]] = []
    parsed = _record_list(parsed_census_doors)
    priced = _record_list(priced_doors)
    no_access = _record_list(explicit_no_access_doors)
    excluded = _record_list(explicit_excluded_doors)
    outputs = _record_list(output_doors)
    defect_records = _record_list(defects)
    for door_record in parsed + priced + no_access + excluded + outputs:
        nested = door_record.get("defects")
        if isinstance(nested, list):
            defect_records.extend(_record_list(nested))

    parsed_keys, _ = _check_identity_collection(parsed, "parsed_census_doors", failures, details)
    priced_keys, _ = _check_identity_collection(priced, "priced_doors", failures, details)
    access_keys, _ = _check_identity_collection(no_access, "explicit_no_access_doors", failures, details)
    excluded_keys, _ = _check_identity_collection(excluded, "explicit_excluded_doors", failures, details)
    output_keys, _ = _check_identity_collection(outputs, "output_doors", failures, details)
    classified_keys = priced_keys | access_keys | excluded_keys
    if not parsed_keys:
        _add_failure(failures, details, "DOOR_CENSUS_MISMATCH", {"error": "parsed census is empty"})
    intersections = (priced_keys & access_keys) | (priced_keys & excluded_keys) | (access_keys & excluded_keys)
    if parsed_keys != classified_keys or parsed_keys != output_keys or intersections:
        _add_failure(
            failures, details, "DOOR_CENSUS_MISMATCH",
            {
                "parsed_only": sorted(_identity_text(key) for key in parsed_keys - classified_keys),
                "classification_only": sorted(_identity_text(key) for key in classified_keys - parsed_keys),
                "output_missing": sorted(_identity_text(key) for key in parsed_keys - output_keys),
                "output_extra": sorted(_identity_text(key) for key in output_keys - parsed_keys),
                "multiple_classifications": sorted(_identity_text(key) for key in intersections),
            },
        )

    all_doors = parsed + priced + no_access + excluded + outputs
    for defect in defect_records:
        parent_id = defect.get("parent_door_id") or defect.get("door_id")
        boundary_related = _defect_spans_chunk_boundary(defect) or defect.get("parent_door_id") is not None
        if defect.get("orphaned_parent") is True or defect.get("chunk_boundary_orphan") is True:
            _add_failure(failures, details, "CHUNK_BOUNDARY_ORPHAN_DEFECT", {"door_id": parent_id, "page_or_row_ref": defect.get("page_or_row_ref")})
            continue
        if boundary_related and parent_id in (None, ""):
            _add_failure(failures, details, "CHUNK_BOUNDARY_ORPHAN_DEFECT", {"door_id": "<missing>", "page_or_row_ref": defect.get("page_or_row_ref")})
            continue
        if parent_id not in (None, ""):
            parent_key = _door_identity({
                "building_or_block": defect.get("building_or_block", defect.get("block", defect.get("building"))),
                "floor_or_location": defect.get("floor_or_location", defect.get("floor", defect.get("location"))),
                "door_id": parent_id,
            })
            if parent_key not in parsed_keys:
                same_id_matches = [key for key in parsed_keys if key[2] == parent_key[2]]
                defect_has_location = any(
                    defect.get(field) not in (None, "")
                    for field in ("building_or_block", "block", "building", "floor_or_location", "floor", "location")
                )
                parent_resolved = len(same_id_matches) == 1 and not defect_has_location
                if not parent_resolved and boundary_related:
                    _add_failure(failures, details, "CHUNK_BOUNDARY_ORPHAN_DEFECT", {"door_id": parent_id, "page_or_row_ref": defect.get("page_or_row_ref")})

    _check_compliance(parsed, financial_inputs, failures, details)
    financial_summary = _financial_reconciliation(financial_inputs, financial_outputs, failures, details)

    # Provenance is mandatory on the complete input/output door and defect surface.
    unanchored_doors = [
        {"door_id": door.get("door_id", door.get("door_uid")), "source_file_present": _has_text(door.get("source_file")),
         "page_or_row_ref_present": _has_text(door.get("page_or_row_ref")), "raw_source_snippet_present": _has_text(door.get("raw_source_snippet"))}
        for door in all_doors if not _anchored(door)
    ]
    unanchored_defects = [
        {"door_id": defect.get("door_id", defect.get("parent_door_id")), "source_file_present": _has_text(defect.get("source_file")),
         "page_or_row_ref_present": _has_text(defect.get("page_or_row_ref")), "raw_source_snippet_present": _has_text(defect.get("raw_source_snippet"))}
        for defect in defect_records if not _anchored(defect)
    ]
    if unanchored_doors or unanchored_defects:
        _add_failure(failures, details, "UNANCHORED_DEFECT_EVIDENCE", {"doors": unanchored_doors, "defects": unanchored_defects})

    census_summary = {
        "parsed_count": len(parsed_keys),
        "priced_count": len(priced_keys),
        "no_access_count": len(access_keys),
        "excluded_count": len(excluded_keys),
        "output_count": len(output_keys),
        "classification_overlap_count": len(intersections),
        "parsed_keys": sorted(_identity_text(key) for key in parsed_keys),
        "output_keys": sorted(_identity_text(key) for key in output_keys),
    }
    blocking_failures = tuple(sorted(failures))
    passed = not blocking_failures
    digest = _digest_payload(passed, INVARIANTS, blocking_failures, census_summary, financial_summary)
    return ReconciliationReport(
        passed=passed,
        invariants_checked=INVARIANTS,
        blocking_failures=blocking_failures,
        census_summary=census_summary,
        financial_summary=financial_summary,
        failure_details=tuple(details),
        reconciliation_hash=digest,
    )


def assert_reconciliation_passed(report: ReconciliationReport | None, expected_hash: str | None) -> None:
    """Fail closed unless the exact, untampered report is a clean PASS."""
    if not isinstance(report, ReconciliationReport):
        raise ReconciliationGateError("HOLD: RECONCILIATION_REPORT_MISSING_OR_INVALID")
    if report.passed is not True:
        raise ReconciliationGateError("HOLD: RECONCILIATION_NOT_PASSED")
    try:
        full_invariant_coverage = tuple(report.invariants_checked) == INVARIANTS
    except TypeError:
        full_invariant_coverage = False
    if not full_invariant_coverage:
        raise ReconciliationGateError("HOLD: RECONCILIATION_INVARIANT_COVERAGE_INCOMPLETE")
    if report.blocking_failures:
        raise ReconciliationGateError("HOLD: RECONCILIATION_BLOCKING_FAILURES_PRESENT")
    if not isinstance(expected_hash, str) or not expected_hash:
        raise ReconciliationGateError("HOLD: RECONCILIATION_HASH_MISSING")
    if not isinstance(report.reconciliation_hash, str) or not report.reconciliation_hash:
        raise ReconciliationGateError("HOLD: RECONCILIATION_HASH_MISSING")
    try:
        recomputed = _digest_payload(
            report.passed,
            report.invariants_checked,
            report.blocking_failures,
            report.census_summary,
            report.financial_summary,
        )
    except (TypeError, ValueError) as exc:
        raise ReconciliationGateError("HOLD: RECONCILIATION_HASH_INVALID") from exc
    if not hmac.compare_digest(recomputed, report.reconciliation_hash) or not hmac.compare_digest(recomputed, expected_hash):
        raise ReconciliationGateError("HOLD: RECONCILIATION_HASH_TAMPERED")

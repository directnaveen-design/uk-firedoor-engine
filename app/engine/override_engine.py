"""Atomic contractor override engine and cryptographic release authorization.

All edits are applied to a deep-copied immutable survey snapshot. The candidate
is repriced with the canonical Decimal kernel and passed through the real Batch 7
reconciliation gate before a new ledger/slip revision is returned. Inputs are
never mutated, and idempotency records are carried in the returned job state.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from app.engine.money import ONE, ZERO, decimal_value, line_total, q2
from app.engine.reconciliation_gate import (
    ReconciliationGateError,
    ReconciliationReport,
    assert_reconciliation_passed,
    normalize_access_status,
    normalize_door_id,
    run_reconciliation_gate,
)
from app.engine.confusion_ledger import ConfusionLedger, build_confusion_ledger
from app.engine.confirmation_slip import ConfirmationSlipArtifacts, render_confirmation_slip

ALLOWED_PATCH_FIELDS = {
    "job_id", "contractor_id", "expected_base_snapshot_hash", "idempotency_key",
    "operator_id", "contractor_confirmation_ref", "timestamp_utc", "operations",
}
RATE_PARAMETERS = {"labour_hourly_rate", "vat_mode", "callout_or_prelims_fixed"}
DOOR_RESOLUTION_FIELDS = {"fire_rating", "leaf_config", "compliance_status"}
VAT_MODES = {
    "STANDARD_20": Decimal("0.20"),
    "CIS_REVERSE_CHARGE_0": Decimal("0.00"),
    "REVERSE_CHARGE_0": Decimal("0.00"),
    "EXEMPT_0": Decimal("0.00"),
    "NOT_VAT_REGISTERED_0": Decimal("0.00"),
}
OPERATION_FIELDS = {
    "SET_DOOR_ACTION": {"type", "door_id", "action_code", "reason"},
    "OVERRIDE_JOB_RATE_PARAM": {"type", "field", "value", "reason"},
    "RESOLVE_DOOR_FIELD": {"type", "door_id", "field", "value", "reason"},
    "EXCLUDE_OR_INCLUDE_DOOR": {"type", "door_id", "include", "reason"},
}


class OverrideRejected(RuntimeError):
    """A patch was rejected without mutating the caller's job state."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


class ReleaseAuthorizationError(RuntimeError):
    """The current confirmation evidence does not authorize release."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ConfirmationEvent:
    contractor_id: str
    slip_hash: str
    confirmed_at_utc: str
    confirmation_ref: str
    operator_id: str | None = None


@dataclass(frozen=True)
class OverrideResult:
    accepted: bool
    status: str
    job_state: dict[str, Any]
    reconciliation_report: ReconciliationReport
    confusion_ledger: ConfusionLedger
    confirmation_slip: ConfirmationSlipArtifacts
    audit_diff: dict[str, Any]
    idempotency_replay: bool
    snapshot_hash: str


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported value for canonical hashing: {type(value).__name__}")


def _canonical(value: Any) -> bytes:
    return json.dumps(_json_safe(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _reject_floats(value: Any, path: str = "override") -> None:
    if isinstance(value, float):
        raise OverrideRejected("FLOAT_FINANCIAL_VALUE_FORBIDDEN", f"Raw float forbidden at {path}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_floats(item, f"{path}[{index}]")


def compute_snapshot_hash(job_state: Mapping[str, Any]) -> str:
    """Hash immutable parsed and commercial state, excluding derived artifacts/audit metadata."""
    parsed = job_state.get("parsed_snapshot")
    if parsed is None:
        parsed = {"doors": job_state.get("doors", []), "defects": job_state.get("defects", [])}
    rate_card = job_state.get("rate_card")
    core = {
        "job_id": job_state.get("job_id"),
        "contractor_id": job_state.get("contractor_id"),
        "parsed_snapshot": parsed,
        "financial_inputs": job_state.get("financial_inputs", {}),
        "financial_outputs": job_state.get("financial_outputs", {}),
        "job_rate_parameters": job_state.get("job_rate_parameters", {}),
        "rate_card": rate_card,
    }
    _reject_floats(core, "job_snapshot")
    return hashlib.sha256(_canonical(core)).hexdigest()


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise OverrideRejected("INVALID_OVERRIDE_TIMESTAMP")
    try:
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise OverrideRejected("INVALID_OVERRIDE_TIMESTAMP") from exc
    if result.tzinfo is None:
        raise OverrideRejected("INVALID_OVERRIDE_TIMESTAMP", "timestamp_utc must contain an explicit UTC offset")
    return result


def _validate_patch(patch: Any) -> dict[str, Any]:
    if not isinstance(patch, Mapping):
        raise OverrideRejected("INVALID_OVERRIDE_SCHEMA")
    unknown = set(patch) - ALLOWED_PATCH_FIELDS
    missing = ALLOWED_PATCH_FIELDS - set(patch)
    if unknown or missing:
        raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", f"Unknown fields {sorted(unknown)}; missing fields {sorted(missing)}")
    for field in ("job_id", "contractor_id", "expected_base_snapshot_hash", "idempotency_key", "operator_id", "contractor_confirmation_ref"):
        if not isinstance(patch.get(field), str) or not patch[field].strip():
            raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", f"{field} must be a non-empty string")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", patch["expected_base_snapshot_hash"]):
        raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", "expected_base_snapshot_hash must be SHA-256 hex")
    _timestamp(patch.get("timestamp_utc"))
    operations = patch.get("operations")
    if not isinstance(operations, list) or not operations:
        raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", "operations must be a non-empty list")
    for index, operation in enumerate(operations):
        if not isinstance(operation, Mapping):
            raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", f"operations[{index}] must be an object")
        op_type = operation.get("type")
        if op_type not in OPERATION_FIELDS:
            raise OverrideRejected("UNKNOWN_OVERRIDE_OPERATION", str(op_type))
        allowed = OPERATION_FIELDS[op_type]
        unknown_op = set(operation) - allowed
        missing_op = allowed - set(operation)
        if unknown_op or missing_op:
            raise OverrideRejected("INVALID_OVERRIDE_SCHEMA", f"operations[{index}] unknown={sorted(unknown_op)} missing={sorted(missing_op)}")
        if not isinstance(operation.get("reason"), str) or not operation["reason"].strip():
            raise OverrideRejected("OVERRIDE_REASON_REQUIRED", f"operations[{index}] requires a reason")
    _reject_floats(patch, "override_patch")
    return copy.deepcopy(dict(patch))


def _snapshot_doors(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    parsed = candidate.get("parsed_snapshot")
    if isinstance(parsed, Mapping):
        doors = parsed.get("doors")
    else:
        doors = candidate.get("doors")
    if not isinstance(doors, list) or any(not isinstance(door, Mapping) for door in doors):
        raise OverrideRejected("INVALID_PARSED_SNAPSHOT", "parsed_snapshot.doors must be a list of objects")
    if isinstance(parsed, Mapping):
        parsed_copy = dict(parsed)
        parsed_copy["doors"] = [dict(door) for door in doors]
        candidate["parsed_snapshot"] = parsed_copy
    else:
        candidate["doors"] = [dict(door) for door in doors]
    return candidate["parsed_snapshot"]["doors"] if isinstance(candidate.get("parsed_snapshot"), Mapping) else candidate["doors"]


def _find_door(doors: list[dict[str, Any]], door_id: str) -> dict[str, Any]:
    wanted = normalize_door_id(door_id)
    matches = [door for door in doors if normalize_door_id(door.get("door_id") or door.get("door_uid")) == wanted]
    if len(matches) != 1:
        raise OverrideRejected("DOOR_NOT_FOUND_OR_AMBIGUOUS", door_id)
    return matches[0]


def _rate_card_item(rate_card: Mapping[str, Any], action_code: str) -> Mapping[str, Any]:
    if rate_card.get("active") is not True or str(rate_card.get("status") or "ACTIVE").upper() not in {"ACTIVE", "CONFIRMED"}:
        raise OverrideRejected("RATE_CARD_NOT_ACTIVE")
    entries = rate_card.get("actions") or rate_card.get("items") or []
    if isinstance(entries, Mapping):
        item = entries.get(action_code)
        candidates = [item] if isinstance(item, Mapping) else []
    elif isinstance(entries, list):
        candidates = [entry for entry in entries if isinstance(entry, Mapping) and str(entry.get("action_code") or entry.get("canonical_sku") or "").upper() == action_code]
    else:
        candidates = []
    matches = [
        item for item in candidates
        if item.get("active") is True and item.get("confirmed_at") not in (None, "")
    ]
    if len(matches) != 1:
        raise OverrideRejected("ACTION_NOT_IN_CONFIRMED_RATE_CARD", action_code)
    return matches[0]


def _labour_rate(candidate: Mapping[str, Any]) -> Decimal:
    params = candidate.get("job_rate_parameters") or {}
    financial_inputs = candidate.get("financial_inputs") or {}
    raw = params.get("labour_hourly_rate", financial_inputs.get("labour_hourly_rate", "0.00"))
    return q2(raw, "labour_hourly_rate")


def _set_door_action(candidate: dict[str, Any], doors: list[dict[str, Any]], operation: Mapping[str, Any], rate_card: Mapping[str, Any]) -> None:
    door = _find_door(doors, str(operation["door_id"]))
    code = str(operation["action_code"]).strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,63}", code):
        raise OverrideRejected("INVALID_DEFECT_CODE", code)
    rate = _rate_card_item(rate_card, code)
    material_rate = rate.get("unit_material_rate_gbp")
    direct_rate = rate.get("unit_rate_gbp")
    labour_minutes_raw = rate.get("labour_minutes", 0)
    if isinstance(labour_minutes_raw, bool) or not isinstance(labour_minutes_raw, int) or labour_minutes_raw < 0:
        raise OverrideRejected("INVALID_RATE_CARD_LABOUR_MINUTES", code)
    if direct_rate is not None:
        unit_rate = q2(direct_rate, f"rate_card.{code}.unit_rate_gbp")
        material_component = None
    else:
        material_component = q2(material_rate, f"rate_card.{code}.unit_material_rate_gbp")
        labour_cost = q2(_labour_rate(candidate) * Decimal(labour_minutes_raw) / Decimal("60"), "action_labour_cost")
        unit_rate = q2(material_component + labour_cost, "action_unit_rate")
    if unit_rate < ZERO:
        raise OverrideRejected("INVALID_RATE_CARD_PRICE", code)
    door["action_code"] = code
    door["remedial_actions"] = [code]
    door["replacement_action"] = code if "REPLACE" in code else None
    door["excluded"] = False
    inputs = candidate.setdefault("financial_inputs", {})
    lines = inputs.setdefault("lines", [])
    if not isinstance(lines, list):
        raise OverrideRejected("INVALID_FINANCIAL_INPUTS")
    old_ids = {
        str(line.get("line_id")) for line in lines
        if isinstance(line, Mapping) and normalize_door_id(line.get("door_id")) == normalize_door_id(door.get("door_id"))
    }
    lines[:] = [
        line for line in lines
        if not isinstance(line, Mapping) or normalize_door_id(line.get("door_id")) != normalize_door_id(door.get("door_id"))
    ]
    new_line: dict[str, Any] = {
        "line_id": f"OVR-{normalize_door_id(door.get('door_id'))}-{code}",
        "door_id": door.get("door_id"),
        "quantity": "1",
        "unit_rate": format(unit_rate, ".2f"),
        "unit_rate_gbp": format(unit_rate, ".2f"),
        "billable": True,
        "verified": True,
        "line_type": "DOOR_ACTION",
        "action_code": code,
        "source": "CONFIRMED_CONTRACTOR_RATE_CARD",
    }
    if material_component is not None:
        new_line["unit_material_rate_gbp"] = format(material_component, ".2f")
        new_line["labour_minutes"] = labour_minutes_raw
    lines.append(new_line)
    door["billable_amount_gbp"] = format(unit_rate, ".2f")
    door["charges_verified"] = True
    door["rate_card_action_code"] = code
    if old_ids:
        door["superseded_line_ids"] = sorted(old_ids)


def _apply_operation(candidate: dict[str, Any], doors: list[dict[str, Any]], operation: Mapping[str, Any], rate_card: Mapping[str, Any]) -> None:
    kind = operation["type"]
    if kind == "SET_DOOR_ACTION":
        _set_door_action(candidate, doors, operation, rate_card)
        return
    if kind == "OVERRIDE_JOB_RATE_PARAM":
        field = operation["field"]
        if not isinstance(field, str) or field not in RATE_PARAMETERS:
            raise OverrideRejected("INVALID_JOB_RATE_PARAMETER", str(field))
        params = candidate.setdefault("job_rate_parameters", {})
        if field == "vat_mode":
            value = str(operation["value"]).strip().upper()
            if value not in VAT_MODES:
                raise OverrideRejected("INVALID_VAT_MODE", value)
            params[field] = value
            candidate.setdefault("financial_inputs", {})["vat_rate"] = format(VAT_MODES[value], "f")
            candidate["financial_inputs"]["vat_mode"] = value
        else:
            value = q2(operation["value"], field)
            params[field] = format(value, ".2f")
            if field == "labour_hourly_rate":
                candidate.setdefault("financial_inputs", {})["labour_hourly_rate"] = format(value, ".2f")
            else:
                candidate.setdefault("financial_inputs", {})["prelims_gbp"] = format(value, ".2f")
        return
    if kind == "RESOLVE_DOOR_FIELD":
        door = _find_door(doors, str(operation["door_id"]))
        field = operation["field"]
        if not isinstance(field, str) or field not in DOOR_RESOLUTION_FIELDS:
            raise OverrideRejected("INVALID_DOOR_RESOLUTION_FIELD", str(field))
        value = operation["value"]
        if field in {"fire_rating", "leaf_config"} and (not isinstance(value, (str, Mapping, list)) or value == ""):
            raise OverrideRejected("INVALID_DOOR_RESOLUTION_VALUE", field)
        if field == "compliance_status":
            status = str(value).strip().upper().replace("-", "_").replace(" ", "_")
            if status not in {"PASS", "COMPLIANT", "FAIL", "NON_COMPLIANT", "NO_ACCESS", "LOCKED", "TENANT_REFUSED", "NOT_INSPECTED", "EXCLUDED"}:
                raise OverrideRejected("INVALID_COMPLIANCE_STATUS", status)
            door["compliance_status"] = status
            door["status"] = status
        else:
            door[field] = copy.deepcopy(value)
        return
    if kind == "EXCLUDE_OR_INCLUDE_DOOR":
        door = _find_door(doors, str(operation["door_id"]))
        include = operation["include"]
        if not isinstance(include, bool):
            raise OverrideRejected("INVALID_EXCLUSION_FLAG")
        inputs = candidate.setdefault("financial_inputs", {})
        lines = inputs.setdefault("lines", [])
        if include is False:
            if not door.get("excluded"):
                door["pre_exclusion_status"] = door.get("compliance_status", door.get("status", "NOT_INSPECTED"))
            door["excluded"] = True
            door["status"] = "EXCLUDED"
            door["compliance_status"] = "EXCLUDED"
            door["exclusion_reason"] = operation["reason"]
            inputs["lines"] = [
                line for line in lines
                if not isinstance(line, Mapping) or normalize_door_id(line.get("door_id")) != normalize_door_id(door.get("door_id"))
            ]
            door["remedial_actions"] = []
            door["billable_amount_gbp"] = "0.00"
        else:
            if door.get("excluded") is not True:
                raise OverrideRejected("DOOR_NOT_EXCLUDED", str(operation["door_id"]))
            door["excluded"] = False
            restore = door.pop("pre_exclusion_status", "NOT_INSPECTED")
            door["status"] = restore
            door["compliance_status"] = restore
            door.pop("exclusion_reason", None)
        return
    raise OverrideRejected("UNKNOWN_OVERRIDE_OPERATION", str(kind))


def _reprice(candidate: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    inputs = candidate.setdefault("financial_inputs", {})
    if not isinstance(inputs, dict):
        inputs = dict(inputs)
        candidate["financial_inputs"] = inputs
    lines = inputs.get("lines", [])
    if not isinstance(lines, list):
        raise OverrideRejected("INVALID_FINANCIAL_INPUTS", "financial_inputs.lines must be a list")
    hourly_rate = _labour_rate(candidate)
    line_totals: dict[str, str] = {}
    door_subtotals: dict[str, Decimal] = {}
    priced_lines: list[dict[str, Any]] = []
    for index, line_value in enumerate(lines):
        if not isinstance(line_value, Mapping):
            raise OverrideRejected("INVALID_FINANCIAL_LINE", f"lines[{index}] must be an object")
        line = dict(line_value)
        line_id = str(line.get("line_id") or f"LINE-{index + 1}")
        if line_id in line_totals:
            raise OverrideRejected("DUPLICATE_FINANCIAL_LINE_ID", line_id)
        if "unit_material_rate_gbp" in line and "labour_minutes" in line:
            minutes = line["labour_minutes"]
            if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
                raise OverrideRejected("INVALID_FINANCIAL_LABOUR_MINUTES", line_id)
            material = q2(line["unit_material_rate_gbp"], f"{line_id}.unit_material_rate_gbp")
            labour = q2(hourly_rate * Decimal(minutes) / Decimal("60"), f"{line_id}.labour_cost")
            unit_rate = q2(material + labour, f"{line_id}.unit_rate")
            line["unit_rate"] = format(unit_rate, ".2f")
            line["unit_rate_gbp"] = format(unit_rate, ".2f")
        total = line_total(
            line.get("quantity", line.get("qty")),
            line.get("unit_rate", line.get("unit_rate_gbp")),
            line.get("leaf_multiplier", "1"),
            line.get("markup_rate", "0"),
        )
        line_totals[line_id] = format(total, ".2f")
        door_key = normalize_door_id(line.get("door_id") or line.get("door_uid")) or "UNASSIGNED"
        door_subtotals[door_key] = door_subtotals.get(door_key, ZERO) + total
        priced_lines.append(line)
    inputs["lines"] = priced_lines
    door_subtotals_q = {key: q2(value, f"door_subtotal.{key}") for key, value in sorted(door_subtotals.items())}
    prelims = q2(inputs.get("prelims_gbp", inputs.get("prelims", "0.00")), "prelims_gbp")
    vat_rate = decimal_value(inputs.get("vat_rate", "0.20"), "vat_rate")
    if vat_rate > ONE:
        raise OverrideRejected("INVALID_VAT_RATE")
    line_sum = q2(sum((Decimal(value) for value in line_totals.values()), ZERO), "line_sum")
    subtotal = q2(line_sum + prelims, "job_subtotal_gbp")
    vat = q2(subtotal * vat_rate, "vat_total_gbp")
    grand = q2(subtotal + vat, "grand_total_gbp")
    outputs = {
        "line_totals": line_totals,
        "door_subtotals": {key: format(value, ".2f") for key, value in door_subtotals_q.items()},
        "prelims_gbp": format(prelims, ".2f"),
        "job_subtotal_gbp": format(subtotal, ".2f"),
        "vat_total_gbp": format(vat, ".2f"),
        "grand_total_gbp": format(grand, ".2f"),
    }
    candidate["financial_outputs"] = outputs
    return inputs, outputs


def _gate_candidate(candidate: dict[str, Any]) -> ReconciliationReport:
    doors = _snapshot_doors(candidate)
    parsed = copy.deepcopy(doors)
    no_access = [
        door for door in parsed
        if normalize_access_status(door.get("access_status") or door.get("compliance_status") or door.get("status")) == "NO_ACCESS"
    ]
    excluded = [
        door for door in parsed
        if door.get("excluded") is True or str(door.get("compliance_status") or door.get("status") or "").upper() == "EXCLUDED"
    ]
    no_access_ids = {normalize_door_id(item.get("door_id")) for item in no_access}
    excluded_ids = {normalize_door_id(item.get("door_id")) for item in excluded}
    priced = [
        door for door in parsed
        if normalize_door_id(door.get("door_id")) not in no_access_ids | excluded_ids
    ]
    parsed_snapshot = candidate.get("parsed_snapshot")
    defects = parsed_snapshot.get("defects", []) if isinstance(parsed_snapshot, Mapping) else candidate.get("defects", [])
    return run_reconciliation_gate(
        parsed_census_doors=parsed,
        priced_doors=priced,
        explicit_no_access_doors=no_access,
        explicit_excluded_doors=excluded,
        output_doors=copy.deepcopy(parsed),
        defects=defects or [],
        financial_inputs=candidate.get("financial_inputs"),
        financial_outputs=candidate.get("financial_outputs"),
    )


def _build_ledger(candidate: Mapping[str, Any], report: ReconciliationReport, doors: list[dict[str, Any]]) -> ConfusionLedger:
    holds = [
        {
            "reason": failure,
            "engine_doubt_reason": failure,
            "source_file": candidate.get("survey_file_name") or candidate.get("source_file"),
            "source_page_or_row": "Job reconciliation",
            "raw_source_text": failure,
        }
        for failure in report.blocking_failures
    ]
    no_access = [
        door for door in doors
        if normalize_access_status(door.get("access_status") or door.get("status") or door.get("compliance_status")) == "NO_ACCESS"
    ]
    excluded = [door for door in doors if door.get("excluded") is True or str(door.get("status") or "").upper() == "EXCLUDED"]
    return build_confusion_ledger(
        holds=holds,
        advisory_warnings=candidate.get("advisory_warnings", []),
        no_access_doors=no_access,
        excluded_doors=excluded,
        replacement_overlap_decisions=candidate.get("replacement_overlap_decisions", []),
        pricing_assumptions=candidate.get("pricing_assumptions", []),
    )


def _verified_slip_job(candidate: Mapping[str, Any], doors: list[dict[str, Any]], ledger: ConfusionLedger) -> dict[str, Any]:
    fin = candidate["financial_outputs"]
    prelims = Decimal(fin["prelims_gbp"])
    job_subtotal = Decimal(fin["job_subtotal_gbp"])
    subtotal_ex_prelims = q2(job_subtotal - prelims, "subtotal_ex_prelims", allow_negative=False)
    census = {"compliant": 0, "remedial": 0, "full_replacement": 0, "no_access": 0, "flagged_excluded": 0}
    display_doors: list[dict[str, Any]] = []
    for door in doors:
        item = copy.deepcopy(door)
        status = str(item.get("compliance_status") or item.get("status") or "").upper().replace("-", "_").replace(" ", "_")
        action = str(item.get("action_code") or item.get("replacement_action") or "").upper().replace(" ", "_")
        if item.get("excluded") is True or status == "EXCLUDED":
            census["flagged_excluded"] += 1
        elif normalize_access_status(item.get("access_status") or status) == "NO_ACCESS":
            census["no_access"] += 1
        elif action in {"FULL_REPLACE", "FULL_REPLACEMENT", "DOORSET_REPLACEMENT", "COMPLETE_DOOR_REPLACEMENT"}:
            census["full_replacement"] += 1
        elif status in {"FAIL", "NON_COMPLIANT"}:
            census["remedial"] += 1
        elif status in {"PASS", "COMPLIANT"}:
            census["compliant"] += 1
        else:
            census["flagged_excluded"] += 1
        door_lines = [
            line for line in candidate["financial_inputs"]["lines"]
            if normalize_door_id(line.get("door_id")) == normalize_door_id(item.get("door_id"))
        ]
        amount = q2(sum((line_total(
            line.get("quantity", line.get("qty")),
            line.get("unit_rate", line.get("unit_rate_gbp")),
            line.get("leaf_multiplier", "1"),
            line.get("markup_rate", "0"),
        ) for line in door_lines), ZERO), "door_display_total")
        item["line_total_gbp"] = format(amount, ".2f")
        item["action"] = item.get("action_code") or item.get("remedial_action") or item.get("replacement_action") or ""
        display_doors.append(item)
    census["total_doors_detected"] = len(doors)
    financial = {
        "subtotal_gbp": format(subtotal_ex_prelims, ".2f"),
        "prelims_gbp": fin["prelims_gbp"],
        "vat_mode": candidate.get("job_rate_parameters", {}).get("vat_mode")
        or candidate["financial_inputs"].get("vat_mode")
        or "STANDARD_20",
        "vat_amount_gbp": fin["vat_total_gbp"],
        "grand_total_gbp": fin["grand_total_gbp"],
    }
    return {
        "job_ref": candidate.get("job_id"),
        "job_id": candidate.get("job_id"),
        "contractor_name": candidate.get("contractor_name") or candidate.get("contractor_id"),
        "survey_file_name": candidate.get("survey_file_name") or candidate.get("source_file"),
        "survey_sha256": candidate.get("survey_sha256"),
        "revision_number": candidate.get("revision_number", 0),
        "rate_card_version": candidate.get("rate_card_version"),
        "rate_card": candidate.get("rate_card"),
        "survey_date": candidate.get("survey_date"),
        "door_census": census,
        "doors": display_doors,
        "financial_summary": financial,
        "advisory_warnings": candidate.get("advisory_warnings", []),
        "blocking_holds": [],
        "no_access_doors": [door for door in display_doors if normalize_access_status(door.get("status")) == "NO_ACCESS"],
        "excluded_doors": [door for door in display_doors if door.get("excluded") is True],
        "replacement_overlap_decisions": candidate.get("replacement_overlap_decisions", []),
        "pricing_assumptions": candidate.get("pricing_assumptions", []),
    }


def _diff(before: Mapping[str, Any], after: Mapping[str, Any], operations: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "job_id": before.get("job_id"),
        "contractor_id": before.get("contractor_id"),
        "revision_before": before.get("revision_number", 0),
        "revision_after": after.get("revision_number", 0),
        "before_snapshot_hash": compute_snapshot_hash(before),
        "after_snapshot_hash": compute_snapshot_hash(after),
        "operations": [_json_safe(dict(operation)) for operation in operations],
        "before_financial_outputs": _json_safe(before.get("financial_outputs", {})),
        "after_financial_outputs": _json_safe(after.get("financial_outputs", {})),
        "prior_slip_hash": before.get("slip_hash"),
        "new_slip_hash": after.get("slip_hash"),
    }


def _result_from_replay(job_state: Mapping[str, Any], record: Mapping[str, Any]) -> OverrideResult:
    replay_state = copy.deepcopy(dict(job_state))
    expected_hash = record.get("resulting_snapshot_hash")
    if not isinstance(expected_hash, str) or compute_snapshot_hash(replay_state) != expected_hash:
        raise OverrideRejected("IDEMPOTENCY_RESULT_UNAVAILABLE")
    report = replay_state.get("_last_reconciliation_report")
    ledger = replay_state.get("_last_confusion_ledger")
    slip = replay_state.get("_last_confirmation_slip")
    audit = replay_state.get("_last_audit_diff")
    if not isinstance(report, ReconciliationReport) or not isinstance(ledger, ConfusionLedger) or not isinstance(slip, ConfirmationSlipArtifacts) or not isinstance(audit, Mapping):
        raise OverrideRejected("IDEMPOTENCY_RESULT_UNAVAILABLE")
    return OverrideResult(
        accepted=True,
        status="IDEMPOTENT_REPLAY",
        job_state=replay_state,
        reconciliation_report=report,
        confusion_ledger=ledger,
        confirmation_slip=slip,
        audit_diff=dict(audit),
        idempotency_replay=True,
        snapshot_hash=expected_hash,
    )


def apply_override_patch(
    job_state: Mapping[str, Any],
    override_patch: Mapping[str, Any],
    *,
    rate_card: Mapping[str, Any],
) -> OverrideResult:
    """Apply a strict override patch atomically and return a new state revision."""
    if not isinstance(job_state, Mapping):
        raise OverrideRejected("INVALID_JOB_STATE")
    patch = _validate_patch(override_patch)
    if patch["job_id"] != str(job_state.get("job_id") or ""):
        raise OverrideRejected("JOB_MISMATCH")
    if patch["contractor_id"] != str(job_state.get("contractor_id") or ""):
        raise OverrideRejected("TENANT_MISMATCH")
    if not isinstance(rate_card, Mapping):
        raise OverrideRejected("RATE_CARD_REQUIRED")
    if str(rate_card.get("contractor_id") or "") != patch["contractor_id"]:
        raise OverrideRejected("TENANT_MISMATCH")
    pinned_rate_card = job_state.get("rate_card")
    if isinstance(pinned_rate_card, Mapping) and _canonical(pinned_rate_card) != _canonical(rate_card):
        raise OverrideRejected("RATE_CARD_SNAPSHOT_MISMATCH")
    idempotency = job_state.get("override_idempotency") or {}
    request_hash = hashlib.sha256(_canonical(patch)).hexdigest()
    if isinstance(idempotency, Mapping) and patch["idempotency_key"] in idempotency:
        previous = idempotency[patch["idempotency_key"]]
        if not isinstance(previous, Mapping) or previous.get("request_hash") != request_hash:
            raise OverrideRejected("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PATCH")
        return _result_from_replay(job_state, previous)
    expected = compute_snapshot_hash(job_state)
    if not hmac.compare_digest(expected, patch["expected_base_snapshot_hash"]):
        raise OverrideRejected("STALE_OVERRIDE_BASE_HASH")

    before = copy.deepcopy(dict(job_state))
    candidate = copy.deepcopy(dict(job_state))
    candidate["rate_card"] = copy.deepcopy(dict(rate_card))
    candidate["rate_card_version"] = rate_card.get("version") or candidate.get("rate_card_version")
    doors = _snapshot_doors(candidate)
    for operation in patch["operations"]:
        _apply_operation(candidate, doors, operation, rate_card)
    inputs, outputs = _reprice(candidate)
    report = _gate_candidate(candidate)
    if not report.passed or report.blocking_failures:
        raise OverrideRejected("RECONCILIATION_GATE_FAILED", "; ".join(report.blocking_failures) or "Reconciliation failed")
    try:
        assert_reconciliation_passed(report, report.reconciliation_hash)
    except ReconciliationGateError as exc:
        raise OverrideRejected("RECONCILIATION_GATE_FAILED", str(exc)) from exc

    next_revision = int(before.get("revision_number", 0)) + 1
    candidate["revision_number"] = next_revision
    ledger = _build_ledger(candidate, report, doors)
    verified_job = _verified_slip_job(candidate, doors, ledger)
    slip = render_confirmation_slip(verified_job)
    candidate["slip_hash"] = slip.slip_hash
    candidate["slip_code"] = slip.slip_code
    candidate["release_state"] = "DRAFT"
    candidate["confirmation_event"] = None
    candidate.pop("confirmation_event_id", None)
    candidate["financial_inputs"] = inputs
    candidate["financial_outputs"] = outputs
    audit_diff = _diff(before, candidate, patch["operations"])
    audit_record = {
        "job_id": candidate.get("job_id"),
        "actor": patch["operator_id"],
        "reason": " | ".join(operation["reason"].strip() for operation in patch["operations"]),
        "cleared_codes": [],
        "prior_release_state": before.get("release_state", "DRAFT"),
        "requested_release_state": "DRAFT",
        "prior_delivery_status": before.get("delivery_status"),
        "output_pdf_sha256": hashlib.sha256(slip.pdf_bytes).hexdigest(),
        "output_xlsx_sha256": None,
        "created_at": patch["timestamp_utc"],
        "contractor_confirmation_ref": patch["contractor_confirmation_ref"],
        "before_after_diff": audit_diff,
    }
    prior_audit = candidate.get("admin_review_clear_audit", [])
    if not isinstance(prior_audit, list):
        raise OverrideRejected("INVALID_AUDIT_LEDGER")
    candidate["admin_review_clear_audit"] = [*prior_audit, audit_record]
    candidate["override_idempotency"] = copy.deepcopy(dict(idempotency)) if isinstance(idempotency, Mapping) else {}
    candidate["_last_reconciliation_report"] = report
    candidate["_last_confusion_ledger"] = ledger
    candidate["_last_confirmation_slip"] = slip
    candidate["_last_audit_diff"] = audit_diff
    resulting_hash = compute_snapshot_hash(candidate)
    candidate["override_idempotency"][patch["idempotency_key"]] = {
        "request_hash": request_hash,
        "resulting_revision_number": next_revision,
        "resulting_snapshot_hash": resulting_hash,
    }
    return OverrideResult(
        accepted=True,
        status="APPLIED",
        job_state=candidate,
        reconciliation_report=report,
        confusion_ledger=ledger,
        confirmation_slip=slip,
        audit_diff=audit_diff,
        idempotency_replay=False,
        snapshot_hash=resulting_hash,
    )


def verify_release_authorization(
    job_state: Mapping[str, Any],
    confirmation_event: ConfirmationEvent | Mapping[str, Any] | None,
    reconciliation_report: ReconciliationReport | None,
    blocking_holds: int | list[Any] | tuple[Any, ...],
) -> bool:
    """Raise unless current tenant-bound slip confirmation and clean gate permit release."""
    if not isinstance(job_state, Mapping):
        raise ReleaseAuthorizationError("JOB_STATE_MISSING")
    if confirmation_event is None:
        raise ReleaseAuthorizationError("CONTRACTOR_CONFIRMATION_MISSING")
    if isinstance(confirmation_event, ConfirmationEvent):
        event = {
            "contractor_id": confirmation_event.contractor_id,
            "slip_hash": confirmation_event.slip_hash,
            "confirmed_at_utc": confirmation_event.confirmed_at_utc,
            "confirmation_ref": confirmation_event.confirmation_ref,
        }
    elif isinstance(confirmation_event, Mapping):
        event = confirmation_event
    else:
        raise ReleaseAuthorizationError("CONTRACTOR_CONFIRMATION_INVALID")
    if event.get("contractor_id") != job_state.get("contractor_id"):
        raise ReleaseAuthorizationError("TENANT_MISMATCH")
    current_hash = job_state.get("slip_hash")
    if not isinstance(current_hash, str) or not current_hash or event.get("slip_hash") != current_hash:
        raise ReleaseAuthorizationError("STALE_CONFIRMATION_SLIP_HASH")
    if isinstance(blocking_holds, bool):
        raise ReleaseAuthorizationError("BLOCKING_HOLD_COUNT_INVALID")
    if isinstance(blocking_holds, int):
        hold_count = blocking_holds
    elif isinstance(blocking_holds, (list, tuple)):
        hold_count = len(blocking_holds)
    else:
        raise ReleaseAuthorizationError("BLOCKING_HOLD_COUNT_INVALID")
    if hold_count != 0:
        raise ReleaseAuthorizationError("UNRESOLVED_BLOCKING_HOLDS")
    if not isinstance(reconciliation_report, ReconciliationReport):
        raise ReleaseAuthorizationError("RECONCILIATION_REPORT_MISSING")
    try:
        assert_reconciliation_passed(reconciliation_report, reconciliation_report.reconciliation_hash)
    except ReconciliationGateError as exc:
        raise ReleaseAuthorizationError("RECONCILIATION_GATE_NOT_PASSED") from exc
    job_state_release = str(job_state.get("release_state") or "DRAFT").upper()
    if job_state_release not in {"DRAFT", "CONFIRMED_RELEASE"}:
        raise ReleaseAuthorizationError("INVALID_RELEASE_STATE")
    return True

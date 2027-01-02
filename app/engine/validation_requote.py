"""Deterministic extraction validation and Decimal-only quote calculations."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math

from app.engine.money import decimal_value, line_total, q2

MONEY = Decimal("0.01")
RATINGS = {
    "FD20", "FD20S", "FD30", "FD30S", "FD60", "FD60S", "FD90", "FD90S", "FD120", "FD120S",
    "EI30", "EI30S", "EI60", "EI60S", "EI90", "EI90S", "EI120", "EI120S",
}
DRC_CIS_NOTICE = (
    "HMRC Domestic Reverse Charge applies (VAT Act 1994, Section 55A / CIS340): "
    "no VAT is charged on this estimate; the VAT-registered customer accounts for "
    "20% reverse-charge VAT where applicable."
)


def money(value) -> Decimal:
    """Canonical 2dp GBP amount; raw binary floats are rejected by the money kernel."""
    return q2(value, "money")


def _decimal_rate(value) -> Decimal:
    """Parse a finite non-negative ratio/percentage rate WITHOUT rounding to 2dp."""
    return decimal_value(value, "rate")


def normalise_vat_treatment(raw: str | None) -> str:
    """Map commercial VAT labels to canonical standard / drc_20 / not_vat_registered / exempt.

    Never silently defaults missing/blank VAT treatment to standard, and never
    conflates exempt with not_vat_registered.
    """
    if raw is None or not str(raw).strip():
        raise ValueError("VAT treatment must be explicitly specified (standard, drc_20, not_vat_registered, or exempt)")
    token = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if token in {"drc", "drc_20", "reverse_charge", "domestic_reverse_charge", "section_55a",
                  "cis_reverse_charge_0", "cis_reverse_charge"}:
        return "drc_20"
    if token in {"non_vat", "not_vat_registered", "no_vat", "unregistered", "not_vat_registered_0"}:
        return "not_vat_registered"
    if token in {"exempt", "vat_exempt", "exempt_0"}:
        return "exempt"
    if token in {"vat", "standard", "standard_20", "std"}:
        return "standard"
    raise ValueError(f"Unsupported VAT treatment: {raw}")


CONFIRMED_ZERO_SITE_FEE_MARKERS = {"CONFIRMED_ZERO", "NOT_APPLICABLE"}


def is_explicit_site_fee(value) -> bool:
    """Return True only when site_fee is an explicit non-negative amount or confirmed-zero marker."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return False
        if raw.upper() in CONFIRMED_ZERO_SITE_FEE_MARKERS:
            return True
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return amount.is_finite() and amount >= 0


def validate_rates(rates: dict) -> dict:
    result = {}
    if "labour_rate_gbp" in rates and rates["labour_rate_gbp"] is not None:
        result["labour_rate_gbp"] = money(rates["labour_rate_gbp"])
    if "site_fee_gbp" in rates and rates["site_fee_gbp"] is not None:
        raw_sf = str(rates["site_fee_gbp"]).strip().upper()
        result["site_fee_gbp"] = Decimal("0.00") if raw_sf in {"CONFIRMED_ZERO", "NOT_APPLICABLE", "NONE"} else money(rates["site_fee_gbp"])
    # Preserve full Decimal precision for percentage/ratio rates (e.g. 0.125 stays 0.125, NOT 0.13).
    for key in ("material_markup", "vat_rate"):
        if key in rates and rates[key] is not None:
            result[key] = _decimal_rate(rates[key])
    if "labour_rate_gbp" in result and result["labour_rate_gbp"] <= 0:
        raise ValueError("labour_rate_gbp must be greater than zero")
    if result.get("material_markup", Decimal("0")) > 1:
        raise ValueError("material_markup must be between 0 and 1")
    if result.get("vat_rate", Decimal("0")) > Decimal("0.50"):
        raise ValueError("vat_rate must be between 0 and 0.50")
    return result


def validate_extraction(preflight_doors: list[dict], extracted_doors: list[dict], *,
                        retry_count: int = 0, preserved_rows: list[dict] | None = None) -> dict:
    expected = [str(d.get("door_id", "")).strip() for d in preflight_doors]
    actual = [str(d.get("door_id", "")).strip() for d in extracted_doors]
    duplicates = sorted(k for k, v in Counter(actual).items() if k and v > 1)
    missing = sorted(set(expected) - set(actual))
    extras = sorted(set(actual) - set(expected))
    invalid_ratings = [d.get("door_id", "") for d in extracted_doors
                       if d.get("rating") not in (None, "", "Unknown", "N/A") and d.get("rating") not in RATINGS]
    preserved_ok = True
    if preserved_rows is not None:
        preserved_ok = all(row in extracted_doors for row in preserved_rows)
    mismatch = len(expected) != len(actual) or bool(duplicates or missing or extras or invalid_ratings) or not preserved_ok
    if any(bool(m.get("is_unmapped")) or str(m.get("part_code", "")).upper() == "UNMAPPED"
           for d in extracted_doors for m in (d.get("materials") or [])):
        return {"action": "hold", "status": "HOLD_UNMAPPED", "missing_ids": missing,
                "duplicate_ids": duplicates, "extra_ids": extras, "invalid_ratings": invalid_ratings}
    if mismatch and retry_count < 1:
        return {"action": "reextract_chunk", "status": "RETRY", "retry_count": 1,
                "missing_ids": missing, "duplicate_ids": duplicates, "extra_ids": extras,
                "invalid_ratings": invalid_ratings, "preserved_rows_ok": preserved_ok}
    if mismatch:
        return {"action": "hold", "status": "VALIDATION_HOLD", "retry_count": retry_count,
                "missing_ids": missing, "duplicate_ids": duplicates, "extra_ids": extras,
                "invalid_ratings": invalid_ratings, "preserved_rows_ok": preserved_ok}
    return {"action": "accept", "status": "VALIDATED", "retry_count": retry_count,
            "missing_ids": [], "duplicate_ids": [], "extra_ids": [], "invalid_ratings": []}


def _strict_int(val, *, minimum: int = 0) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite() or d < minimum or d != d.to_integral_value():
        return None
    return int(d)


def _strict_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return val == 1
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no", "null", "none", ""}:
            return False
    return default


def calculate_quote(payload: dict, adjustments: dict | None = None) -> dict:
    """Reprice an already-extracted canonical payload; never invokes a model or mutates credits."""
    adjustments = adjustments or {}
    doors = payload.get("doors")
    if not isinstance(doors, list):
        raise ValueError("Canonical payload must contain a doors list")
    excluded = {str(x) for x in adjustments.get("exclude_door_ids", [])}
    rates = dict(payload.get("rates") or payload.get("commercial") or {})
    if "hourly_rate" in rates and "labour_rate_gbp" not in rates:
        rates["labour_rate_gbp"] = rates.pop("hourly_rate")
    rates.update({k: v for k, v in adjustments.items() if k == "labour_rate_gbp"})

    raw_site_fee = rates.get("site_fee_gbp", rates.get("site_fee"))
    supplied = {
        "labour_rate_gbp": rates.get("labour_rate_gbp"),
        "material_markup": rates.get("material_markup"),
        "vat_rate": rates.get("vat_rate"),
        "site_fee_gbp": raw_site_fee,
    }
    supplied = {key: value for key, value in supplied.items() if value not in (None, "")}
    parsed = validate_rates(supplied)

    raw_vat_treatment = (
        adjustments.get("vat_treatment")
        or payload.get("vat_treatment")
        or rates.get("vat_treatment")
    )
    raw_vat_mode = (
        adjustments.get("vat_mode")
        or payload.get("vat_mode")
        or rates.get("vat_mode")
    )
    mode_treatment = normalise_vat_treatment(raw_vat_mode) if raw_vat_mode is not None and str(raw_vat_mode).strip() else None
    treatment = normalise_vat_treatment(raw_vat_treatment) if raw_vat_treatment is not None and str(raw_vat_treatment).strip() else None
    if mode_treatment and treatment and mode_treatment != treatment:
        return {
            "status": "HOLD_VAT_MODE_CONFLICT",
            "quote_blocked": True,
            "reason": "VAT mode and VAT treatment conflict; confirm the contractor profile before repricing",
        }
    vat_treatment = mode_treatment or treatment
    if vat_treatment is None:
        return {
            "status": "HOLD_VAT_TREATMENT",
            "quote_blocked": True,
            "reason": "Explicit VAT treatment or supported VAT mode is missing",
        }
    if vat_treatment == "exempt":
        return {
            "status": "HOLD_VAT_EXEMPT",
            "quote_blocked": True,
            "vat_treatment": "exempt",
            "reason": "VAT-exempt treatment requires explicit manual confirmation and cannot default to standard or not_vat_registered",
        }
    cis_mentioned = _strict_bool(payload.get("cis_mentioned") or rates.get("cis_mentioned"), False)
    client_show_markup = _strict_bool(
        payload.get("client_show_markup", rates.get("client_show_markup", False)), False
    )

    required_rate_fields = ("labour_rate_gbp", "material_markup", "vat_rate")
    missing_rates = [field for field in required_rate_fields if rates.get(field) in (None, "")]
    if not is_explicit_site_fee(raw_site_fee):
        missing_rates.append("site_fee_gbp")
    if missing_rates:
        return {"status": "HOLD_NO_RATE", "reason": "Approved contractor rates are missing",
                "missing_rate_fields": missing_rates}

    labour_rate = parsed["labour_rate_gbp"]
    markup = parsed.get("material_markup", Decimal("0"))
    vat_rate_input = parsed.get("vat_rate", Decimal("0"))
    site_fee = parsed["site_fee_gbp"]
    sku_overrides = adjustments.get("contractor_sku_overrides") or {}
    markup_pct_exact = (markup * Decimal("100")).normalize()
    markup_pct_str = format(markup_pct_exact, "f")

    active_doors = [d for d in doors if str(d.get("door_id", "")) not in excluded]
    if not active_doors:
        return {
            "status": "NO_REMEDIALS_REQUIRED",
            "hourly_rate_gbp": str(labour_rate),
            "material_markup_pct": markup_pct_str,
            "labour_minutes": 0,
            "labour_gbp": "0.00",
            "material_base_gbp": "0.00",
            "material_markup_gbp": "0.00",
            "material_total_gbp": "0.00",
            "site_fee_gbp": "0.00",
            "prelims_gbp": "0.00",
            "subtotal_gbp": "0.00",
            "job_subtotal": "0.00",
            "vat_gbp": "0.00",
            "vat_amount": "0.00",
            "gross_gbp": "0.00",
            "grand_total": "0.00",
            "net_total_gbp": "0.00",
            "vat_total_gbp": "0.00",
            "gross_total_gbp": "0.00",
            "indicative_drc_vat_gbp": "0.00",
            "vat_treatment": vat_treatment,
            "effective_vat_rate": "0.00",
            "cis_mentioned": cis_mentioned,
            "cis_drc_notice": DRC_CIS_NOTICE if vat_treatment == "drc_20" else None,
            "client_show_markup": client_show_markup,
            "material_lines": [],
            "excluded_door_ids": sorted(excluded),
        }

    labour_minutes = 0
    material_base = Decimal("0.00")
    lines = []
    door_cost_rows = []
    for door in active_doors:
        door_id = str(door.get("door_id", ""))
        door_uid = str(door.get("door_uid") or door_id)
        materials = door.get("materials") or []
        raw_mins = door.get("labour_mins", door.get("est_time_minutes"))
        door_mins_explicit: int | None = None
        if raw_mins is not None and raw_mins != "":
            door_mins_explicit = _strict_int(raw_mins, minimum=0)
            if door_mins_explicit is None:
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Door labour minutes value is invalid or negative; manual review is required",
                }
        door_lines_start = len(lines)
        door_line_mins_sum = 0
        door_material_base = Decimal("0.00")
        any_material_mins_explicit = False
        for material in materials:
            code = str(material.get("part_code") or "")
            if material.get("is_unmapped") or code.upper() == "UNMAPPED":
                return {"status": "HOLD_UNMAPPED", "quote_blocked": True, "reason": "Unmapped material prevents quote release"}
            qty = _strict_int(material.get("qty"), minimum=1)
            if qty is None:
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Material quantity is missing or invalid; manual specification review is required",
                }
            # Support CEIL_PACK material billing qty vs labour install qty strictly validated via Decimal.
            pack_rule_raw = str(material.get("pack_rule") or "").strip().upper()
            if not pack_rule_raw:
                return {"status": "HOLD_UNMAPPED", "quote_blocked": True,
                        "reason": "Rate-card pack_rule is missing; manual specification review is required"}
            pack_rule = pack_rule_raw
            if pack_rule not in {"CEIL_PACK", "UNIT", "PACK_EXEMPT", "ADJUSTMENT"}:
                return {"status": "HOLD_UNMAPPED", "quote_blocked": True,
                        "reason": f"Unsupported pack_rule '{pack_rule}'; manual review is required"}
            pack_size_raw = material.get("pack_size")
            pack_size_val: int | None = None
            if pack_rule == "CEIL_PACK":
                if pack_size_raw in (None, ""):
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "CEIL_PACK pack_size is missing; manual specification review is required",
                    }
                pack_size_val = _strict_int(pack_size_raw, minimum=1)
                if pack_size_val is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "CEIL_PACK pack_size must be a positive integer; manual specification review is required",
                    }
            supplied_mat_qty = material.get("mat_billing_qty")
            supplied_mat_qty_val = None
            if supplied_mat_qty is not None:
                supplied_mat_qty_val = _strict_int(supplied_mat_qty, minimum=0)
                if supplied_mat_qty_val is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "Material billing quantity is invalid or negative; manual specification review is required",
                    }
            if pack_rule == "CEIL_PACK":
                expected_mat_qty = (qty + pack_size_val - 1) // pack_size_val
                if expected_mat_qty < 1 or (supplied_mat_qty_val is not None and supplied_mat_qty_val != expected_mat_qty):
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "CEIL_PACK billing quantity conflicts with validated quantity/pack_size; manual review is required",
                    }
                mat_qty = expected_mat_qty
            elif pack_rule in {"UNIT", "PACK_EXEMPT"}:
                if supplied_mat_qty_val is not None and supplied_mat_qty_val != qty:
                    return {"status": "HOLD_UNMAPPED", "quote_blocked": True,
                            "reason": "UNIT/PACK_EXEMPT billing quantity conflicts with physical quantity"}
                mat_qty = qty
            else:  # ADJUSTMENT is the only rule with an independently supplied billing quantity.
                mat_qty = supplied_mat_qty_val if supplied_mat_qty_val is not None else qty
            if material.get("lab_install_qty") is not None:
                lab_qty = _strict_int(material.get("lab_install_qty"), minimum=0)
                if lab_qty is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "Labour install quantity is invalid or negative; manual specification review is required",
                    }
            else:
                lab_qty = qty

            raw_unit_cost = material.get("unit_cost_gbp", material.get("unit_price_gbp"))
            if raw_unit_cost is None or raw_unit_cost == "":
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Material unit cost is missing; approved trade pricing is required",
                }
            sku = sku_overrides.get(code, code)
            unit = money(raw_unit_cost)
            allow_zero = bool(material.get("allow_zero_rate") is True)
            is_ease_adjust = sku.upper() == "LABOUR_EASE_ADJUST" or code.upper() == "LABOUR_EASE_ADJUST"

            raw_mat_mins = material.get("unit_labour_mins")
            if raw_mat_mins is None or raw_mat_mins == "":
                raw_mat_mins = material.get("labour_minutes")
            if raw_mat_mins is not None and raw_mat_mins != "":
                unit_mins = _strict_int(raw_mat_mins, minimum=0)
                if unit_mins is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "Material unit_labour_mins is invalid or negative; manual review is required",
                    }
                any_material_mins_explicit = True
            else:
                unit_mins = 0

            if is_ease_adjust:
                if unit != Decimal("0.00"):
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "LABOUR_EASE_ADJUST must have £0.00 material rate",
                    }
                if unit_mins <= 0 and not (door_mins_explicit is not None and door_mins_explicit > 0):
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "LABOUR_EASE_ADJUST requires positive labour minutes",
                    }
            elif unit == Decimal("0.00") and not allow_zero:
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Zero-price ordinary SKU is not permitted without explicit allow_zero_rate authorisation",
                }

            line = line_total(mat_qty, unit)
            material_base = q2(material_base + line, "material_base_gbp")
            door_material_base = q2(door_material_base + line, "door_material_base_gbp")
            door_line_mins_sum += lab_qty * unit_mins
            description = str(
                material.get("description")
                or material.get("part_needed")
                or material.get("custom_description")
                or sku
            )
            unit_label = str(
                material.get("unit")
                or ("Adjustment" if is_ease_adjust else "Unit")
            )
            line_entry = {
                "door_id": door_id,
                "door_uid": door_uid,
                "part_code": sku,
                "description": description,
                "unit": unit_label,
                "pack_rule": pack_rule,
                "qty": qty,
                "mat_billing_qty": mat_qty,
                "lab_install_qty": lab_qty,
                "unit_labour_mins": unit_mins,
                "unit_cost_gbp": str(unit),
                "unit_material_gbp": str(unit),
                "line_total": str(line),
                "line_total_gbp": str(line),
            }
            if pack_size_val is not None:
                line_entry["pack_size"] = pack_size_val
            if allow_zero:
                line_entry["allow_zero_rate"] = True
            lines.append(line_entry)

        if door_mins_explicit is not None:
            # Ensure canonical material_lines sum reconciles to door labour_mins when line-level mins were omitted,
            # without corrupting the physical lab_install_qty count.
            if not any_material_mins_explicit and door_mins_explicit > 0 and len(lines) > door_lines_start:
                first_line = lines[door_lines_start]
                orig_lab_qty = first_line["lab_install_qty"]
                if orig_lab_qty > 0 and door_mins_explicit % orig_lab_qty == 0:
                    first_line["unit_labour_mins"] = door_mins_explicit // orig_lab_qty
            door_labour_minutes = door_mins_explicit
            labour_minutes += door_mins_explicit
        else:
            door_labour_minutes = door_line_mins_sum
            labour_minutes += door_line_mins_sum
        door_cost_rows.append({
            "door_id": door_id,
            "labour_minutes": door_labour_minutes,
            "material_base": door_material_base,
        })

    # Round each priced door once, then conserve every penny through job subtotal, VAT and grand total.
    door_subtotals = []
    labour = Decimal("0.00")
    material_markup_gbp = Decimal("0.00")
    door_subtotal_sum = Decimal("0.00")
    for door_row in door_cost_rows:
        door_labour = q2((Decimal(door_row["labour_minutes"]) * labour_rate) / Decimal("60"), "door_labour_gbp")
        door_markup = q2(door_row["material_base"] * markup, "door_material_markup_gbp")
        door_material_total = q2(door_row["material_base"] + door_markup, "door_material_total_gbp")
        door_subtotal = q2(door_labour + door_material_total, "door_subtotal")
        labour = q2(labour + door_labour, "labour_gbp")
        material_markup_gbp = q2(material_markup_gbp + door_markup, "material_markup_gbp")
        door_subtotal_sum = q2(door_subtotal_sum + door_subtotal, "door_subtotal_sum")
        door_subtotals.append({
            "door_id": door_row["door_id"],
            "labour_gbp": str(door_labour),
            "material_base_gbp": str(door_row["material_base"]),
            "material_markup_gbp": str(door_markup),
            "material_total_gbp": str(door_material_total),
            "door_subtotal": str(door_subtotal),
            "door_subtotal_gbp": str(door_subtotal),
        })
    material_total = q2(material_base + material_markup_gbp, "material_total_gbp")
    prelims = q2(site_fee, "prelims_gbp")
    job_subtotal = q2(door_subtotal_sum + prelims, "job_subtotal")
    subtotal = job_subtotal

    if vat_treatment == "drc_20":
        effective_vat_rate = Decimal("0.00")
        vat = Decimal("0.00")
        indicative_drc_vat = q2(subtotal * Decimal("0.20"), "indicative_drc_vat_gbp")
        cis_drc_notice = DRC_CIS_NOTICE
    elif vat_treatment == "not_vat_registered":
        effective_vat_rate = Decimal("0.00")
        vat = Decimal("0.00")
        indicative_drc_vat = Decimal("0.00")
        cis_drc_notice = None
    else:
        effective_vat_rate = vat_rate_input
        vat = q2(subtotal * effective_vat_rate, "vat_amount")
        indicative_drc_vat = Decimal("0.00")
        # Never claim "no VAT is charged" when standard VAT > 0 is actually charged!
        cis_drc_notice = (
            "CIS mentioned in correspondence — confirm in writing whether standard VAT or HMRC Section 55A Domestic Reverse Charge applies before releasing."
            if cis_mentioned
            else None
        )

    gross = q2(subtotal + vat, "grand_total")
    result = {
        "status": "REQUOTE_READY",
        "hourly_rate_gbp": str(labour_rate),
        "material_markup_pct": markup_pct_str,
        "labour_minutes": labour_minutes,
        "labour_gbp": str(labour),
        "material_base_gbp": str(material_base.quantize(MONEY, rounding=ROUND_HALF_UP)),
        "material_markup_gbp": str(material_markup_gbp),
        "material_total_gbp": str(material_total),
        "site_fee_gbp": str(site_fee),
        "prelims_gbp": str(prelims),
        "subtotal_gbp": str(job_subtotal),
        "job_subtotal": str(job_subtotal),
        "vat_gbp": str(vat),
        "vat_amount": str(vat),
        "gross_gbp": str(gross),
        "grand_total": str(gross),
        "net_total_gbp": str(job_subtotal),
        "vat_total_gbp": str(vat),
        "gross_total_gbp": str(gross),
        "door_subtotals": door_subtotals,
        "indicative_drc_vat_gbp": str(indicative_drc_vat),
        "vat_treatment": vat_treatment,
        "effective_vat_rate": str(effective_vat_rate),
        "cis_mentioned": cis_mentioned,
        "cis_drc_notice": cis_drc_notice,
        "client_show_markup": client_show_markup,
        "material_lines": lines,
        "excluded_door_ids": sorted(excluded),
    }
    canonical = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    result["output_sha256"] = hashlib.sha256(canonical).hexdigest()
    return result

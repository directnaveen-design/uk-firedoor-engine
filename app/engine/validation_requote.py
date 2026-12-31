"""Deterministic extraction validation and Decimal-only quote calculations."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math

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
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid monetary value") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("Rates and amounts must be finite and non-negative")
    return amount.quantize(MONEY, rounding=ROUND_HALF_UP)


def _decimal_rate(value) -> Decimal:
    """Parse a finite non-negative ratio/percentage rate WITHOUT rounding to 2dp."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid rate value") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("Rates and amounts must be finite and non-negative")
    return amount


def normalise_vat_treatment(raw: str | None) -> str:
    """Map commercial VAT labels to canonical standard / drc_20 / not_vat_registered."""
    if raw is None or not str(raw).strip():
        return "standard"
    token = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if token in {"drc", "drc_20", "reverse_charge", "domestic_reverse_charge", "section_55a"}:
        return "drc_20"
    if token in {"non_vat", "not_vat_registered", "no_vat", "unregistered", "exempt"}:
        return "not_vat_registered"
    if token in {"vat", "standard", "standard_20", "std"}:
        return "standard"
    raise ValueError(f"Unsupported VAT treatment: {raw}")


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

    raw_vat_treatment = (
        adjustments.get("vat_treatment")
        or payload.get("vat_treatment")
        or rates.get("vat_treatment")
    )
    vat_treatment = normalise_vat_treatment(raw_vat_treatment)
    cis_mentioned = _strict_bool(payload.get("cis_mentioned") or rates.get("cis_mentioned"), False)
    client_show_markup = _strict_bool(
        payload.get("client_show_markup", rates.get("client_show_markup", False)), False
    )

    supplied = {
        "labour_rate_gbp": rates.get("labour_rate_gbp"),
        "material_markup": rates.get("material_markup"),
        "vat_rate": rates.get("vat_rate"),
        "site_fee_gbp": rates.get("site_fee_gbp", rates.get("site_fee")),
    }
    supplied = {key: value for key, value in supplied.items() if value not in (None, "")}
    parsed = validate_rates(supplied)
    required_rate_fields = ("labour_rate_gbp", "material_markup", "vat_rate")
    missing_rates = [field for field in required_rate_fields if rates.get(field) in (None, "")]
    if missing_rates:
        return {"status": "HOLD_NO_RATE", "reason": "Approved contractor rates are missing",
                "missing_rate_fields": missing_rates}

    labour_rate = parsed["labour_rate_gbp"]
    markup = parsed.get("material_markup", Decimal("0"))
    vat_rate_input = parsed.get("vat_rate", Decimal("0"))
    site_fee = parsed.get("site_fee_gbp", Decimal("0.00"))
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
            "subtotal_gbp": "0.00",
            "vat_gbp": "0.00",
            "gross_gbp": "0.00",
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
    for door in active_doors:
        door_id = str(door.get("door_id", ""))
        materials = door.get("materials") or []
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
            pack_rule = str(material.get("pack_rule") or "").upper()
            pack_size_raw = material.get("pack_size")
            if material.get("mat_billing_qty") is not None:
                mat_qty = _strict_int(material.get("mat_billing_qty"), minimum=0)
                if mat_qty is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "Material billing quantity is invalid or negative; manual specification review is required",
                    }
            elif pack_rule == "CEIL_PACK" and pack_size_raw not in (None, ""):
                pack_size = _strict_int(pack_size_raw, minimum=1)
                if pack_size is None:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "CEIL_PACK pack_size must be a positive integer; manual specification review is required",
                    }
                mat_qty = int(math.ceil(qty / pack_size))
                if mat_qty < 1:
                    return {
                        "status": "HOLD_UNMAPPED",
                        "quote_blocked": True,
                        "reason": "Computed CEIL_PACK billing quantity is invalid; manual specification review is required",
                    }
            else:
                mat_qty = qty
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
            line = (unit * mat_qty).quantize(MONEY, rounding=ROUND_HALF_UP)
            material_base += line
            lines.append({
                "door_id": door_id,
                "door_uid": str(door.get("door_uid") or door_id),
                "part_code": sku,
                "qty": qty,
                "mat_billing_qty": mat_qty,
                "lab_install_qty": lab_qty,
                "unit_cost_gbp": str(unit),
                "line_total_gbp": str(line),
            })
        raw_mins = door.get("labour_mins", door.get("est_time_minutes"))
        if raw_mins is not None and raw_mins != "":
            door_mins = _strict_int(raw_mins, minimum=0)
            if door_mins is None:
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Door labour minutes value is invalid or negative; manual review is required",
                }
            labour_minutes += door_mins

    # Multiply before dividing to avoid repeating-decimal noise on 1/60 half-penny ties.
    labour = ((Decimal(labour_minutes) * labour_rate) / Decimal(60)).quantize(MONEY, rounding=ROUND_HALF_UP)
    material_markup_gbp = (material_base * markup).quantize(MONEY, rounding=ROUND_HALF_UP)
    material_total = (material_base + material_markup_gbp).quantize(MONEY, rounding=ROUND_HALF_UP)
    subtotal = (labour + material_total + site_fee).quantize(MONEY, rounding=ROUND_HALF_UP)

    if vat_treatment == "drc_20":
        effective_vat_rate = Decimal("0.00")
        vat = Decimal("0.00")
        indicative_drc_vat = (subtotal * Decimal("0.20")).quantize(MONEY, rounding=ROUND_HALF_UP)
        cis_drc_notice = DRC_CIS_NOTICE
    elif vat_treatment == "not_vat_registered":
        effective_vat_rate = Decimal("0.00")
        vat = Decimal("0.00")
        indicative_drc_vat = Decimal("0.00")
        cis_drc_notice = None
    else:
        effective_vat_rate = vat_rate_input
        vat = (subtotal * effective_vat_rate).quantize(MONEY, rounding=ROUND_HALF_UP)
        indicative_drc_vat = Decimal("0.00")
        # Never claim "no VAT is charged" when standard VAT > 0 is actually charged!
        cis_drc_notice = (
            "CIS mentioned in correspondence — confirm in writing whether standard VAT or HMRC Section 55A Domestic Reverse Charge applies before releasing."
            if cis_mentioned
            else None
        )

    gross = (subtotal + vat).quantize(MONEY, rounding=ROUND_HALF_UP)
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
        "subtotal_gbp": str(subtotal),
        "vat_gbp": str(vat),
        "gross_gbp": str(gross),
        "net_total_gbp": str(subtotal),
        "vat_total_gbp": str(vat),
        "gross_total_gbp": str(gross),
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

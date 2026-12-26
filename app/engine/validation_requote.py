"""Deterministic extraction validation and Decimal-only quote calculations."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json

MONEY = Decimal("0.01")
RATINGS = {"FD30", "FD30S", "FD60", "FD60S", "FD90S", "FD120S"}


def money(value) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid monetary value") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("Rates and amounts must be finite and non-negative")
    return amount.quantize(MONEY, rounding=ROUND_HALF_UP)


def validate_rates(rates: dict) -> dict:
    result = {}
    for key in ("labour_rate_gbp", "material_markup", "vat_rate", "site_fee_gbp"):
        if key in rates and rates[key] is not None:
            result[key] = money(rates[key])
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
        # PASS and NO_ACCESS rows are compared as complete canonical objects, not paraphrases.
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
    # Validate every supplied value before deciding whether the rate card is incomplete.
    # This ensures a negative/NaN/Infinity value cannot be hidden by a different missing field.
    supplied = {
        "labour_rate_gbp": rates.get("labour_rate_gbp"),
        "material_markup": rates.get("material_markup"),
        "vat_rate": rates.get("vat_rate"),
        "site_fee_gbp": rates.get("site_fee_gbp", rates.get("site_fee")),
    }
    supplied = {key: value for key, value in supplied.items() if value not in (None, "")}
    parsed = validate_rates(supplied)
    required_rate_fields = ("labour_rate_gbp", "material_markup", "vat_rate")
    missing_rates = [field for field in required_rate_fields if rates.get(field, rates.get("site_fee") if field == "site_fee_gbp" else None) in (None, "")]
    if missing_rates:
        return {"status": "HOLD_NO_RATE", "reason": "Approved contractor rates are missing",
                "missing_rate_fields": missing_rates}
    labour_rate = parsed["labour_rate_gbp"]
    markup = parsed.get("material_markup", Decimal("0"))
    vat_rate = parsed.get("vat_rate", Decimal("0"))
    site_fee = parsed.get("site_fee_gbp", Decimal("0.00"))
    sku_overrides = adjustments.get("contractor_sku_overrides") or {}
    labour_minutes = 0
    material_base = Decimal("0.00")
    lines = []
    for door in doors:
        door_id = str(door.get("door_id", ""))
        if door_id in excluded:
            continue
        materials = door.get("materials") or []
        for material in materials:
            code = str(material.get("part_code") or "")
            if material.get("is_unmapped") or code.upper() == "UNMAPPED":
                return {"status": "HOLD_UNMAPPED", "quote_blocked": True, "reason": "Unmapped material prevents quote release"}
            raw_qty = material.get("qty")
            try:
                qty_decimal = Decimal(str(raw_qty))
            except (InvalidOperation, ValueError, TypeError):
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Material quantity is missing or invalid; manual specification review is required",
                }
            if not qty_decimal.is_finite() or qty_decimal <= 0 or qty_decimal != qty_decimal.to_integral_value():
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Material quantity is missing or invalid; manual specification review is required",
                }
            qty = int(qty_decimal)
            raw_unit_cost = material.get("unit_cost_gbp", material.get("unit_price_gbp"))
            if raw_unit_cost is None or raw_unit_cost == "":
                return {
                    "status": "HOLD_UNMAPPED",
                    "quote_blocked": True,
                    "reason": "Material unit cost is missing; approved trade pricing is required",
                }
            sku = sku_overrides.get(code, code)
            unit = money(raw_unit_cost)
            line = (unit * qty).quantize(MONEY, rounding=ROUND_HALF_UP)
            material_base += line
            lines.append({"door_id": door_id, "part_code": sku, "qty": qty,
                          "unit_cost_gbp": str(unit), "line_total_gbp": str(line)})
        labour_minutes += int(door.get("labour_mins", door.get("est_time_minutes", 0)) or 0)
    labour = (Decimal(labour_minutes) / Decimal(60) * labour_rate).quantize(MONEY, rounding=ROUND_HALF_UP)
    material_total = (material_base * (Decimal("1") + markup)).quantize(MONEY, rounding=ROUND_HALF_UP)
    subtotal = (labour + material_total + site_fee).quantize(MONEY, rounding=ROUND_HALF_UP)
    vat = (subtotal * vat_rate).quantize(MONEY, rounding=ROUND_HALF_UP)
    gross = (subtotal + vat).quantize(MONEY, rounding=ROUND_HALF_UP)
    result = {"status": "REQUOTE_READY", "labour_minutes": labour_minutes,
              "labour_gbp": str(labour), "material_base_gbp": str(material_base.quantize(MONEY)),
              "material_total_gbp": str(material_total), "site_fee_gbp": str(site_fee),
              "subtotal_gbp": str(subtotal), "vat_gbp": str(vat), "gross_gbp": str(gross),
              "net_total_gbp": str(subtotal), "vat_total_gbp": str(vat), "gross_total_gbp": str(gross),
              "material_lines": lines, "excluded_door_ids": sorted(excluded)}
    canonical = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    result["output_sha256"] = hashlib.sha256(canonical).hexdigest()
    return result

"""Strict, versioned UK contractor rate cards and replacement compatibility."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import re
from typing import Any

from .money import decimal_value, q2

VAT_RATES = {"STANDARD_20": Decimal("0.20"), "CIS_REVERSE_CHARGE_0": Decimal("0.00"), "EXEMPT_0": Decimal("0.00")}
RATINGS = ("FD30", "FD30S", "FD60", "FD60S")
LEAF_CONFIGS = ("SINGLE", "DOUBLE_LEAF")


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {str(k): _canonical(value[k]) for k in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


@dataclass(frozen=True)
class ContractorRateCard:
    tenant_id: str
    contractor_id: str
    rate_card_id: str
    rate_card_version: int
    effective_from: str
    currency: str
    labour_hourly_rate: Decimal
    callout_or_prelims_fixed: Decimal
    material_markup_pct: Decimal
    vat_mode: str
    vat_rate: Decimal
    fire_rating_rates: dict[str, Decimal]
    door_leaf_multipliers: dict[str, Decimal]
    canonical_defect_unit_rates: dict[str, Decimal]
    full_leaf_replacement_rates: dict[str, Decimal]
    full_doorset_replacement_rates: dict[str, Decimal]
    superseded_by_leaf_replacement: frozenset[str]
    additive_with_leaf_replacement: frozenset[str]
    hmrc_reverse_charge_invoice_text: str | None
    rate_card_hash: str


def validate_rate_card(raw: dict[str, Any]) -> ContractorRateCard:
    required = ("tenant_id", "contractor_id", "rate_card_id", "rate_card_version", "effective_from",
                "currency", "labour_hourly_rate", "callout_or_prelims_fixed", "material_markup_pct",
                "vat_mode", "vat_rate", "fire_rating_rates", "door_leaf_multipliers",
                "canonical_defect_unit_rates", "full_leaf_replacement_rates",
                "full_doorset_replacement_rates", "superseded_by_leaf_replacement",
                "additive_with_leaf_replacement")
    missing = [k for k in required if k not in raw]
    if missing:
        raise ValueError("Missing rate-card fields: " + ", ".join(missing))
    if raw["currency"] != "GBP":
        raise ValueError("Only GBP rate cards are supported")
    if not isinstance(raw["rate_card_version"], int) or isinstance(raw["rate_card_version"], bool) or raw["rate_card_version"] < 1:
        raise ValueError("rate_card_version must be a positive integer")
    mode = raw["vat_mode"]
    if mode not in VAT_RATES:
        raise ValueError("Unsupported vat_mode")
    vat_rate = decimal_value(raw["vat_rate"], "vat_rate")
    if vat_rate != VAT_RATES[mode]:
        raise ValueError("vat_mode and vat_rate are inconsistent")
    notice = raw.get("hmrc_reverse_charge_invoice_text")
    if mode == "CIS_REVERSE_CHARGE_0" and (not isinstance(notice, str) or not notice.strip()):
        raise ValueError("HMRC reverse-charge invoice text is mandatory")
    def rates_map(name: str, keys: tuple[str, ...] | None = None) -> dict[str, Decimal]:
        value = raw[name]
        if not isinstance(value, dict) or not value:
            raise ValueError(f"{name} must be a non-empty object")
        if keys is not None and set(value) != set(keys):
            raise ValueError(f"{name} must contain exactly {', '.join(keys)}")
        return {str(k): q2(v, f"{name}.{k}") for k, v in value.items()}
    fire = rates_map("fire_rating_rates", RATINGS)
    leaf = rates_map("door_leaf_multipliers", LEAF_CONFIGS)
    if any(v <= 0 for v in leaf.values()):
        raise ValueError("door leaf multipliers must be positive")
    defect = rates_map("canonical_defect_unit_rates")
    leaf_repl = rates_map("full_leaf_replacement_rates")
    doorset_repl = rates_map("full_doorset_replacement_rates")
    superseded = frozenset(raw["superseded_by_leaf_replacement"])
    additive = frozenset(raw["additive_with_leaf_replacement"])
    if superseded & additive:
        raise ValueError("Replacement compatibility categories must be disjoint")
    for name in ("tenant_id", "contractor_id", "rate_card_id", "effective_from"):
        if not isinstance(raw[name], str) or not raw[name].strip():
            raise ValueError(f"{name} must be non-empty")
    body = {k: v for k, v in raw.items() if k != "rate_card_hash"}
    digest = hashlib.sha256(json.dumps(_canonical(body), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    supplied_hash = raw.get("rate_card_hash")
    if supplied_hash is not None and supplied_hash != digest:
        raise ValueError("rate_card_hash mismatch")
    return ContractorRateCard(
        tenant_id=raw["tenant_id"], contractor_id=raw["contractor_id"], rate_card_id=raw["rate_card_id"],
        rate_card_version=raw["rate_card_version"], effective_from=raw["effective_from"], currency="GBP",
        labour_hourly_rate=q2(raw["labour_hourly_rate"]), callout_or_prelims_fixed=q2(raw["callout_or_prelims_fixed"]),
        material_markup_pct=decimal_value(raw["material_markup_pct"], "material_markup_pct"),
        vat_mode=mode, vat_rate=vat_rate, fire_rating_rates=fire, door_leaf_multipliers=leaf,
        canonical_defect_unit_rates=defect, full_leaf_replacement_rates=leaf_repl,
        full_doorset_replacement_rates=doorset_repl, superseded_by_leaf_replacement=superseded,
        additive_with_leaf_replacement=additive, hmrc_reverse_charge_invoice_text=notice, rate_card_hash=digest)


def replacement_compatibility(items: list[dict[str, Any]], *, full_leaf_replacement: bool,
                              rate_card: ContractorRateCard) -> tuple[list[dict[str, Any]], list[str]]:
    kept: list[dict[str, Any]] = []
    holds: list[str] = []
    for item in items:
        code = str(item.get("part_code") or item.get("defect_code") or "")
        if not full_leaf_replacement:
            kept.append(item)
        elif code in rate_card.superseded_by_leaf_replacement:
            kept.append({**item, "pricing_status": "SUPERSEDED_BY_FULL_REPLACEMENT",
                         "advisory_warning": "Suppressed because full leaf replacement supersedes this item."})
        elif code in rate_card.additive_with_leaf_replacement:
            kept.append(item)
        else:
            holds.append(f"REPLACEMENT_OVERLAP_REVIEW:{code}")
    return kept, holds

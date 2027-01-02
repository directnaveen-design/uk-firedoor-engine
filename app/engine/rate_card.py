"""Strict, versioned UK contractor rate cards and replacement compatibility."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import os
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


class RateCardMetadataError(ValueError):
    """A versioned contractor rate card is missing, inconsistent, or tampered."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def verify_rate_card_metadata(
    rate_rows: list[dict[str, Any]],
    metadata_payload: dict[str, Any] | None = None,
    *,
    require_versioned: bool | None = None,
) -> tuple[dict[str, Any], ContractorRateCard | None]:
    """Verify the canonical SHA-256 payload and consistent row-level provenance."""
    strict = (
        os.getenv("REQUIRE_VERSIONED_RATE_CARD", "false").strip().lower() in {"1", "true", "yes", "on"}
        if require_versioned is None else bool(require_versioned)
    )
    rows = [row for row in (rate_rows or []) if isinstance(row, dict)]
    fields = ("rate_card_id", "rate_card_version", "rate_card_hash")
    present = any(any(row.get(key) not in (None, "") for key in fields) for row in rows)
    if not present:
        if strict:
            raise RateCardMetadataError("RATE_CARD_NOT_FOUND_OR_INVALID")
        return {"rate_card_provenance_status": "UNVERSIONED_LEGACY"}, None
    if not rows or any(any(row.get(key) in (None, "") for key in fields) for row in rows):
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    bindings = {
        (str(row["rate_card_id"]), row["rate_card_version"], str(row["rate_card_hash"]))
        for row in rows
    }
    if len(bindings) != 1:
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    card_id, version, digest = next(iter(bindings))
    if (not card_id or isinstance(version, bool) or not isinstance(version, int)
            or version < 1 or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    if not isinstance(metadata_payload, dict):
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    if (str(metadata_payload.get("rate_card_id") or "") != card_id
            or metadata_payload.get("rate_card_version") != version
            or str(metadata_payload.get("rate_card_hash") or "") != digest):
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    try:
        card = validate_rate_card(metadata_payload)
    except (TypeError, ValueError, KeyError):
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH") from None
    if card.rate_card_hash != digest:
        raise RateCardMetadataError("RATE_CARD_HASH_MISMATCH")
    return {
        "rate_card_provenance_status": "VERIFIED",
        "rate_card_id": card.rate_card_id,
        "rate_card_version": card.rate_card_version,
        "rate_card_hash": card.rate_card_hash,
    }, card


def _replacement_door(door: dict[str, Any]) -> bool:
    text = " ".join(str(door.get(k) or "") for k in
                    ("required_works", "proposed_action", "remedial_action", "actions_verbatim"))
    return bool(re.search(
        r"(?i)\b(?:full|complete|entire)\b.{0,30}\b(?:fire\s+)?(?:door\s+)?(?:leaf|doorset|door\s+set)\b"
        r"|\b(?:replace|replacement)\b.{0,40}\b(?:complete|full|entire)\b.{0,20}\b(?:leaf|doorset|door\s+set)\b",
        text,
    )) or any(
        any(token in str(item.get("part_code") or "").upper()
            for token in ("DOORSET", "FULL_LEAF_REPLACEMENT", "COMPLETE_LEAF"))
        for item in (door.get("materials") or []) if isinstance(item, dict)
    )


def _rating_key(raw: Any) -> str | None:
    value = re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())
    return value if value in RATINGS else None


def _leaf_config(door: dict[str, Any]) -> str | None:
    raw = str(door.get("leaf_config") or "").strip().upper().replace(" ", "_")
    if raw in LEAF_CONFIGS:
        return raw
    count = door.get("leaf_count")
    if not isinstance(count, bool) and str(count).strip() in {"1", "1.0"}:
        return "SINGLE"
    if not isinstance(count, bool) and str(count).strip() in {"2", "2.0"}:
        return "DOUBLE_LEAF"
    kind = str(door.get("door_type") or "").casefold()
    if "double" in kind or "pair" in kind:
        return "DOUBLE_LEAF"
    if "single" in kind:
        return "SINGLE"
    return None


def replacement_fail_closed_holds(
    failed_doors: list[dict[str, Any]], rate_card: ContractorRateCard
) -> list[dict[str, str]]:
    """Return explicit replacement rating/config/rate/overlap holds."""
    holds: list[dict[str, str]] = []
    for door in failed_doors:
        if not isinstance(door, dict) or not _replacement_door(door):
            continue
        door_id = str(door.get("door_id") or "Unknown")
        rating = _rating_key(door.get("rating"))
        config = _leaf_config(door)
        if rating is None:
            holds.append({"door_id": door_id, "code": "AMBIGUOUS_FIRE_RATING_FOR_PRICING"})
        if config is None or config not in rate_card.door_leaf_multipliers:
            holds.append({"door_id": door_id, "code": "AMBIGUOUS_DOOR_LEAF_CONFIG"})
        if rating is not None and rating not in rate_card.full_leaf_replacement_rates and rating not in rate_card.full_doorset_replacement_rates:
            holds.append({"door_id": door_id, "code": "UNPRICED_DEFECT_RATE_MISSING"})
        minor_items = [
            item for item in (door.get("materials") or [])
            if isinstance(item, dict)
            and not any(token in str(item.get("part_code") or "").upper()
                        for token in ("DOORSET", "FULL_LEAF_REPLACEMENT", "COMPLETE_LEAF"))
        ]
        _kept, overlaps = replacement_compatibility(
            minor_items, full_leaf_replacement=True, rate_card=rate_card,
        )
        for overlap in overlaps:
            holds.append({"door_id": door_id, "code": "REPLACEMENT_OVERLAP_REVIEW", "detail": overlap})
    return holds


def qs_remedial_outlier_advisories(
    failed_doors: list[dict[str, Any]], rate_card: ContractorRateCard
) -> list[dict[str, str]]:
    """Exact Decimal >85% minor-remedial cost advisory against authoritative replacement rate."""
    from decimal import ROUND_HALF_UP

    warnings: list[dict[str, str]] = []
    for door in failed_doors:
        if not isinstance(door, dict) or _replacement_door(door):
            continue
        status = str(door.get("status") or "fail").strip().casefold().replace(" ", "_")
        if status in {"no_access", "noaccess"}:
            continue
        rating, config = _rating_key(door.get("rating")), _leaf_config(door)
        if rating is None or config is None:
            continue
        if rating in rate_card.full_leaf_replacement_rates:
            base_rate = rate_card.full_leaf_replacement_rates[rating]
        elif rating in rate_card.full_doorset_replacement_rates:
            base_rate = rate_card.full_doorset_replacement_rates[rating]
        else:
            continue
        denominator = q2(base_rate * rate_card.door_leaf_multipliers[config], "replacement_reference_cost")
        if denominator <= Decimal("0.00"):
            continue
        material_base = Decimal("0.00")
        complete = True
        for item in (door.get("materials") or []):
            if not isinstance(item, dict) or item.get("line_total_gbp") in (None, ""):
                complete = False
                break
            try:
                material_base += decimal_value(item["line_total_gbp"], "minor_remedial_line_total")
            except (TypeError, ValueError):
                complete = False
                break
        raw_minutes = door.get("labour_mins")
        if isinstance(raw_minutes, bool) or raw_minutes in (None, ""):
            complete = False
        if not complete:
            continue
        try:
            minutes = decimal_value(raw_minutes, "minor_remedial_labour_minutes")
            if minutes < 0 or minutes != minutes.to_integral_value():
                continue
            # Match the canonical quote's per-door ex-VAT calculation: material markup
            # and rounded labour are included; job-level prelims and VAT are excluded.
            material_total = q2(material_base * (Decimal("1.00") + rate_card.material_markup_pct))
            labour_total = q2((minutes * rate_card.labour_hourly_rate) / Decimal("60"))
            numerator = q2(material_total + labour_total)
        except (TypeError, ValueError):
            continue
        if numerator <= Decimal("0.85") * denominator:
            continue
        ratio = (numerator / denominator * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        warning = {
            "code": "QS_REMEDIAL_EXCEEDS_85_PCT_REPLACEMENT",
            "door_id": str(door.get("door_id") or "Unknown"),
            "minor_remedial_total": format(q2(numerator), ".2f"),
            "replacement_reference_cost": format(denominator, ".2f"),
            "ratio_pct": format(ratio, ".2f"),
        }
        door["advisory_warning"] = warning
        warnings.append(warning)
    return warnings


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

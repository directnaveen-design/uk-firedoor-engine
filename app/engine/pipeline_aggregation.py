"""Nullable-safe summary aggregation for deterministic pipeline handoff."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


def aggregate_failed_door_totals(failed_doors: list[dict[str, Any]]) -> dict[str, Any]:
    """Treat missing duration as zero for diagnostics; never coerce invalid/negative money or durations."""
    records = [door for door in failed_doors if isinstance(door, dict)]
    labour_minutes = Decimal("0")
    missing_parts_door_ids: list[str] = []
    missing_labour_door_ids: list[str] = []
    known_parts_totals: list[Decimal] = []

    for door in records:
        door_label = str(door.get("door_id") or "Unknown")
        raw_mins = door.get("labour_mins")
        if raw_mins not in (None, ""):
            if isinstance(raw_mins, bool):
                missing_labour_door_ids.append(door_label)
            else:
                try:
                    mins = Decimal(str(raw_mins))
                    if not mins.is_finite() or mins < 0:
                        missing_labour_door_ids.append(door_label)
                    else:
                        labour_minutes += mins
                except (InvalidOperation, TypeError, ValueError, OverflowError):
                    missing_labour_door_ids.append(door_label)

        raw_total = door.get("total_parts_gbp")
        if raw_total is None or isinstance(raw_total, bool):
            missing_parts_door_ids.append(door_label)
            continue
        try:
            amount = Decimal(str(raw_total))
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            missing_parts_door_ids.append(door_label)
            continue
        if not amount.is_finite() or amount < 0:
            missing_parts_door_ids.append(door_label)
            continue
        known_parts_totals.append(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    total_hours = (labour_minutes / Decimal("60")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    blocked = bool(missing_parts_door_ids or missing_labour_door_ids)
    if not records:
        state = "NO_REMEDIALS_REQUIRED"
    elif blocked:
        state = "QUOTE_BLOCKED"
    else:
        state = "READY"
    return {
        "total_labour_hrs": float(total_hours),
        "total_base_mat": None if missing_parts_door_ids else float(sum(known_parts_totals, Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "missing_parts_door_ids": missing_parts_door_ids,
        "missing_labour_door_ids": missing_labour_door_ids,
        "quote_blocked": blocked,
        "release_state": state,
    }

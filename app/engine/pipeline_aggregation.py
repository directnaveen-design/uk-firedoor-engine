"""Nullable-safe summary aggregation for deterministic pipeline handoff."""
from __future__ import annotations

import math
from typing import Any


def aggregate_failed_door_totals(failed_doors: list[dict[str, Any]]) -> dict[str, Any]:
    """Treat missing duration as zero for diagnostics; never coerce missing money."""
    records = [door for door in failed_doors if isinstance(door, dict)]
    labour_minutes = sum(float(door.get("labour_mins") or 0) for door in records)
    missing_parts_door_ids: list[str] = []
    known_parts_totals: list[float] = []

    for door in records:
        raw_total = door.get("total_parts_gbp")
        if raw_total is None or isinstance(raw_total, bool):
            missing_parts_door_ids.append(str(door.get("door_id") or "Unknown"))
            continue
        try:
            amount = float(raw_total)
        except (TypeError, ValueError, OverflowError):
            missing_parts_door_ids.append(str(door.get("door_id") or "Unknown"))
            continue
        if not math.isfinite(amount) or amount < 0:
            missing_parts_door_ids.append(str(door.get("door_id") or "Unknown"))
            continue
        known_parts_totals.append(amount)

    return {
        "total_labour_hrs": round(labour_minutes / 60.0, 2),
        "total_base_mat": None if missing_parts_door_ids else round(sum(known_parts_totals), 2),
        "missing_parts_door_ids": missing_parts_door_ids,
        "quote_blocked": bool(missing_parts_door_ids),
        "release_state": "QUOTE_BLOCKED" if missing_parts_door_ids else "READY",
    }

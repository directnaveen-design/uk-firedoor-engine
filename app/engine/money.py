"""Canonical Decimal-only GBP money and quantity kernel for Batch 6."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

PENNY = Decimal("0.01")
ZERO = Decimal("0.00")
ONE = Decimal("1")


def decimal_value(value: Any, field: str, *, allow_negative: bool = False) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{field} must not be a float; supply Decimal, string, or integer")
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    if result < 0 and not allow_negative:
        raise ValueError(f"{field} must not be negative")
    return result


def q2(value: Any, field: str = "money", *, allow_negative: bool = False) -> Decimal:
    return decimal_value(value, field, allow_negative=allow_negative).quantize(PENNY, rounding=ROUND_HALF_UP)


def quantity(value: Any, field: str = "quantity") -> Decimal:
    result = decimal_value(value, field)
    if result < 0:
        raise ValueError(f"{field} must not be negative")
    return result


def hours(value: Any, field: str = "hours") -> Decimal:
    return quantity(value, field)


def line_total(qty: Any, unit_rate: Any, leaf_multiplier: Any = "1", markup_rate: Any = "0") -> Decimal:
    q = quantity(qty, "qty")
    rate = q2(unit_rate, "unit_rate")
    multiplier = decimal_value(leaf_multiplier, "leaf_multiplier")
    markup = decimal_value(markup_rate, "markup_rate")
    if multiplier < 0 or markup < 0:
        raise ValueError("multipliers and markup must be non-negative")
    return q2(q * rate * multiplier * (ONE + markup), "line_total")


def serialize_money(value: Any) -> str:
    return format(q2(value), ".2f")


def assert_no_floats(value: Any, path: str = "output") -> None:
    if isinstance(value, float):
        raise TypeError(f"float forbidden in priced output at {path}")
    if isinstance(value, dict):
        for key, item in value.items():
            assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            assert_no_floats(item, f"{path}[{index}]")

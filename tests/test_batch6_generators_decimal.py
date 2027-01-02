"""Focused Decimal boundary and half-up rounding tests for generators.py."""
from decimal import Decimal

import pytest

import generators


def test_generator_money_uses_half_up_penny_rounding():
    assert generators._r2(Decimal("1.005")) == Decimal("1.01")
    assert generators._r2(Decimal("2.675")) == Decimal("2.68")
    assert generators._r2(Decimal("0.004")) == Decimal("0.00")


def test_commercial_inputs_reject_binary_float_values():
    assert generators._safe_decimal("55.005", None) == Decimal("55.005")
    assert generators._safe_decimal(55.005, None) is None
    with pytest.raises(TypeError):
        generators._r2(55.005)


def test_material_unit_rates_are_decimal_and_penny_quantized():
    material = generators.get_door_materials({
        "door_id": "SYN-001",
        "materials": [{
            "part_code": "HINGE_GD13",
            "part_needed": "Grade 13 hinge",
            "qty": 2,
            "unit_cost_gbp": "7.255",
        }],
    })
    assert material[0]["unit_cost_gbp"] == Decimal("7.26")
    assert isinstance(material[0]["unit_cost_gbp"], Decimal)


def test_float_material_rate_fails_closed_to_unmapped():
    material = generators.get_door_materials({
        "door_id": "SYN-002",
        "materials": [{
            "part_code": "HINGE_GD13",
            "part_needed": "Grade 13 hinge",
            "qty": 2,
            "unit_cost_gbp": 7.25,
        }],
    })
    assert material[0]["is_unmapped"] is True
    assert material[0]["unit_cost_gbp"] is None

import pytest

from app.engine.pipeline_aggregation import aggregate_failed_door_totals


def test_nullable_deterministic_totals_preserve_unknown_commercial_values():
    failed_doors = [
        {"door_id": "D-01", "labour_mins": None, "total_parts_gbp": None,
         "qty": None, "unit_cost_gbp": None, "is_unmapped": True},
        {"door_id": "D-02", "labour_mins": 20, "total_parts_gbp": 12.50,
         "qty": None, "unit_cost_gbp": None, "is_unmapped": True},
    ]

    result = aggregate_failed_door_totals(failed_doors)

    assert result["total_labour_hrs"] == pytest.approx(0.33)
    assert result["total_base_mat"] is None
    assert result["missing_parts_door_ids"] == ["D-01"]
    assert result["quote_blocked"] is True
    assert result["release_state"] == "QUOTE_BLOCKED"
    assert result["quote_blocked"] is True
    assert result["release_state"] == "QUOTE_BLOCKED"
    assert failed_doors[0]["qty"] is None
    assert failed_doors[0]["unit_cost_gbp"] is None
    assert failed_doors[1]["qty"] is None
    assert failed_doors[1]["unit_cost_gbp"] is None


def test_nullable_deterministic_totals_sum_only_when_all_commercial_values_exist():
    failed_doors = [
        {"door_id": "D-01", "labour_mins": 15, "total_parts_gbp": 10.25},
        {"door_id": "D-02", "labour_mins": 30, "total_parts_gbp": 2.50},
    ]

    result = aggregate_failed_door_totals(failed_doors)

    assert result["total_labour_hrs"] == 0.75
    assert result["total_base_mat"] == 12.75
    assert result["missing_parts_door_ids"] == []
    assert result["quote_blocked"] is False
    assert result["release_state"] == "READY"


def test_invalid_commercial_total_fails_closed_instead_of_becoming_zero():
    result = aggregate_failed_door_totals([
        {"door_id": "D-01", "labour_mins": None, "total_parts_gbp": "TBD"},
    ])

    assert result["total_base_mat"] is None
    assert result["missing_parts_door_ids"] == ["D-01"]

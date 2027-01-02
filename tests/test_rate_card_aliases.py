"""Focused tests for LABOUR_EASE_ADJUST pricing, hardened customer match_aliases, and duplicate SKU blocking."""

import pytest

import catalog
import main


def _rate_row(
    customer_id: str,
    sku: str,
    rate: str | float | None,
    minutes: int | float | None,
    *,
    desc: str = "",
    unit: str = "Unit",
    aliases=None,
    active: bool = True,
    confirmed_at: str | None = "2026-12-01T00:00:00Z",
):
    return {
        "customer_id": customer_id,
        "canonical_sku": sku,
        "description": desc or sku,
        "unit": unit,
        "unit_material_rate_gbp": rate,
        "labour_minutes": minutes,
        "pack_rule": "UNIT",
        "match_aliases": aliases if aliases is not None else [],
        "active": active,
        "confirmed_at": confirmed_at,
    }


def test_seven_new_catalog_skus_are_identification_only():
    expected = {
        "CLOSER_OH_EN3_5": "Unit",
        "HARDWOOD_LIPPING_3MM": "Metre",
        "HARDWOOD_LIPPING_4MM": "Metre",
        "GLAZING_BEAD_REFIX_TAPE_10X2": "Door",
        "GLAZING_BEAD_REFIX_TAPE_15X2": "Door",
        "HINGE_GRADE13_PAD_KIT_EACH": "Each",
        "LABOUR_EASE_ADJUST": "Adjustment",
    }
    for sku, unit in expected.items():
        assert sku in catalog.PARTS_CATALOG
        entry = catalog.PARTS_CATALOG[sku]
        assert entry["unit"] == unit
        assert entry["unit_price_gbp"] is None
        assert entry["labour_minutes"] is None
        assert entry["labour_review_required"] is True


def test_rate_match_tokens_prevents_30min_matching_30m():
    assert "30m" not in main._rate_match_tokens("Certifire BS 476-22 30min letterplate")
    assert "60m" not in main._rate_match_tokens("60min rated intumescent seal")
    assert "30m" in main._rate_match_tokens("30m perimeter roll")
    assert main._approved_alias_occurs("Certifire 30min seal", "30m seal") is False
    assert main._approved_alias_occurs(
        "Supply and fit 1x Lorient LAS8001si automatic drop-down acoustic/smoke seal (915mm).",
        "Lorient LAS8001si 915mm",
    ) is False  # non-contiguous tokens
    assert main._approved_alias_occurs(
        "Supply and fit 1x Lorient LAS8001si 915mm automatic drop-down seal.",
        "Lorient LAS8001si 915mm",
    ) is True


def test_labour_ease_adjust_valid_pricing_and_fail_closed_rates():
    valid_row = _rate_row(
        "cust_1", "LABOUR_EASE_ADJUST", "0.00", 30, desc="Ease and Adjust Door", unit="Adjustment"
    )
    door = {
        "door_id": "D-01",
        "materials": [{"part_code": "LABOUR_EASE_ADJUST", "qty": 1, "unit": "Adjustment", "part_needed": "Ease and adjust leaf"}],
    }
    res = main.apply_customer_rate_cards([door], [valid_row], "cust_1")
    assert res["ready"] is True
    assert res["release_state"] == "READY"
    assert door["labour_mins"] == 30
    assert door["total_parts_gbp"] == "0.00"
    assert door["materials"][0]["unit"] == "Adjustment"
    assert door["materials"][0]["unit_cost_gbp"] == "0.00"
    assert door["materials"][0]["line_total_gbp"] == "0.00"
    assert door["materials"][0]["lab_install_qty"] == 1
    assert door["materials"][0]["is_unmapped"] is False

    # Multi-defect door with valid LABOUR_EASE_ADJUST + UNMAPPED item MUST stay QUOTE_BLOCKED
    mixed_door = {
        "door_id": "D-02",
        "materials": [
            {"part_code": "LABOUR_EASE_ADJUST", "qty": 1, "unit": "Adjustment", "part_needed": "Ease and adjust"},
            {"part_code": "UNMAPPED", "qty": 1, "part_needed": "Bespoke unknown part"},
        ],
    }
    res_mixed = main.apply_customer_rate_cards([mixed_door], [valid_row], "cust_1")
    assert res_mixed["ready"] is False
    assert res_mixed["release_state"] == "QUOTE_BLOCKED"
    assert mixed_door["materials"][0]["part_code"] == "LABOUR_EASE_ADJUST"
    assert mixed_door["materials"][0]["is_unmapped"] is False
    assert mixed_door["materials"][1]["is_unmapped"] is True

    # Missing, non-zero material rate, 0 minutes, fractional minutes, None minutes -> all HOLD
    bad_rate_cases = [
        [],
        [_rate_row("cust_1", "LABOUR_EASE_ADJUST", "5.00", 30, unit="Adjustment")],
        [_rate_row("cust_1", "LABOUR_EASE_ADJUST", "0.00", 0, unit="Adjustment")],
        [_rate_row("cust_1", "LABOUR_EASE_ADJUST", "0.00", 22.5, unit="Adjustment")],
        [_rate_row("cust_1", "LABOUR_EASE_ADJUST", "0.00", None, unit="Adjustment")],
    ]
    for rows in bad_rate_cases:
        d = {"door_id": "D-03", "materials": [{"part_code": "LABOUR_EASE_ADJUST", "qty": 1, "unit": "Adjustment"}]}
        out = main.apply_customer_rate_cards([d], rows, "cust_1")
        assert out["ready"] is False
        assert out["release_state"] == "QUOTE_BLOCKED"
        assert d["materials"][0]["is_unmapped"] is True


def test_normalize_raw_materials_labour_ease_adjust_qty_validation():
    ok_items, ok_inv, _ = main.normalize_raw_materials(
        {"door_id": "D-1", "materials": [{"part_code": "LABOUR_EASE_ADJUST", "qty": 1, "part_needed": "Ease & adjust"}]},
        client_supplied=False,
    )
    assert ok_inv is False
    assert ok_items[0]["part_code"] == "LABOUR_EASE_ADJUST"
    assert ok_items[0]["qty"] == 1
    assert ok_items[0]["unit"] == "Adjustment"

    bad_items, bad_inv, _ = main.normalize_raw_materials(
        {"door_id": "D-2", "materials": [{"part_code": "LABOUR_EASE_ADJUST", "qty": 2, "part_needed": "Ease & adjust"}]},
        client_supplied=False,
    )
    assert bad_inv is True
    assert bad_items[0]["part_code"] == "UNMAPPED"
    assert bad_items[0]["qty"] is None

    single_bad, single_inv, _ = main.normalize_raw_materials(
        {"door_id": "D-3", "part_code": "LABOUR_EASE_ADJUST", "qty": 2, "part_needed": "Ease & adjust"},
        client_supplied=False,
    )
    assert single_inv is True
    assert single_bad[0]["part_code"] == "UNMAPPED"
    assert single_bad[0]["qty"] is None


def test_phrase_aliases_scoping_malformed_conflicts_and_duplicate_skus():
    # Phrase alias match works for active confirmed row belonging to exact customer
    drop_row = _rate_row(
        "cust_1",
        "DROP_SEAL_915",
        "42.00",
        25,
        desc="915mm Automatic Drop Seal",
        unit="Unit",
        aliases=["lorient las8001si automatic drop-down seal"],
    )
    door_ok = {
        "door_id": "D-10",
        "materials": [{
            "part_code": "UNMAPPED",
            "qty": 1,
            "part_needed": "Supply and fit 1x Lorient LAS8001si automatic drop-down seal (915mm).",
        }],
    }
    res = main.apply_customer_rate_cards([door_ok], [drop_row], "cust_1")
    assert res["ready"] is True
    assert door_ok["materials"][0]["part_code"] == "DROP_SEAL_915"

    # Cross-customer, inactive, confirmed_at=None all rejected
    for bad_row in [
        _rate_row("cust_2", "DROP_SEAL_915", "42.00", 25, aliases=["lorient las8001si automatic drop-down seal"]),
        _rate_row("cust_1", "DROP_SEAL_915", "42.00", 25, aliases=["lorient las8001si automatic drop-down seal"], active=False),
        _rate_row("cust_1", "DROP_SEAL_915", "42.00", 25, aliases=["lorient las8001si automatic drop-down seal"], confirmed_at=None),
    ]:
        d = {"door_id": "D-11", "materials": [{"part_code": "UNMAPPED", "qty": 1, "part_needed": "Supply and fit 1x Lorient LAS8001si automatic drop-down seal."}]}
        assert main.apply_customer_rate_cards([d], [bad_row], "cust_1")["ready"] is False

    # Malformed non-list match_aliases must not break canonical_sku indexing
    malformed_row = _rate_row("cust_1", "DROP_SEAL_915", "42.00", 25, aliases="not-a-list")
    d_exact = {"door_id": "D-12", "materials": [{"part_code": "DROP_SEAL_915", "qty": 1}]}
    assert main.apply_customer_rate_cards([d_exact], [malformed_row], "cust_1")["ready"] is True

    # Conflicting phrase aliases across 2 distinct valid PARTS_CATALOG SKUs -> UNMAPPED / QUOTE_BLOCKED
    r1 = _rate_row("cust_1", "DROP_SEAL_915", "42.00", 25, aliases=["automatic drop seal"])
    r2 = _rate_row("cust_1", "DROP_SEAL_1000", "48.00", 25, aliases=["automatic drop seal"])
    d_conflict = {"door_id": "D-13", "materials": [{"part_code": "UNMAPPED", "qty": 1, "part_needed": "Fit 1x automatic drop seal"}]}
    assert main.apply_customer_rate_cards([d_conflict], [r1, r2], "cust_1")["ready"] is False
    assert d_conflict["materials"][0]["part_code"] == "UNMAPPED"

    # Duplicate active confirmed rows for same canonical_sku within a customer -> blocked (ambiguous)
    dup1 = _rate_row("cust_1", "DROP_SEAL_915", "42.00", 25)
    dup2 = _rate_row("cust_1", "DROP_SEAL_915", "49.00", 30)
    d_dup = {"door_id": "D-14", "materials": [{"part_code": "DROP_SEAL_915", "qty": 1}]}
    assert main.apply_customer_rate_cards([d_dup], [dup1, dup2], "cust_1")["ready"] is False
    assert d_dup["materials"][0]["is_unmapped"] is True

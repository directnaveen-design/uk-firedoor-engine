"""Focused tests for exact, fail-closed catalogue alias resolution in normalize_raw_materials()."""

import pytest

import main


def _norm(desc: str, qty, rating: str | None = "FD30S"):
    door = {
        "door_id": "D-01",
        "rating": rating,
        "materials": [{"part_code": "UNMAPPED", "qty": qty, "custom_description": desc}],
    }
    return main.normalize_raw_materials(door, client_supplied=False)


def test_exact_safe_aliases_resolve_with_confirmed_rating():
    items, invalid, _ = _norm(
        "Rake out painted-over seals and install 1x 5.2m single-leaf perimeter set "
        "(3x 2.1m lengths) of 15x4mm combined intumescent & brush smoke seal.",
        3,
        rating="FD30S",
    )
    assert invalid is False
    assert items[0]["part_code"] == "INTUM_STRIP_15X4_SMOKE_2100"
    assert items[0]["qty"] == 3

    items, invalid, _ = _norm(
        "Renew 1x double-leaf perimeter & meeting stile set (8.4m / 4x 2.1m lengths) "
        "of 20x4mm combined intumescent & brush smoke seal.",
        4,
        rating="FD60S",
    )
    assert invalid is False
    assert items[0]["part_code"] == "INTUM_STRIP_20X4_2100"
    assert items[0]["qty"] == 4

    items, invalid, _ = _norm(
        "Supply and fix 1x 'Fire Door Keep Locked' BS EN ISO 7010 mandatory circular sign "
        "(76mm dia, rigid PVC) to external corridor face.",
        1,
        rating="FD30S",
    )
    assert invalid is False
    assert items[0]["part_code"] == "SIGN_KEEP_LOCKED_PVC"
    assert items[0]["qty"] == 1


@pytest.mark.parametrize(
    "desc,qty,rating",
    [
        # Conflicting rating (20x4mm on FD30S door)
        (
            "Renew 1x 5.2m single-leaf perimeter set (3x 2.1m lengths) of 20x4mm combined intumescent & brush smoke seal.",
            3,
            "FD30S",
        ),
        # Conflicting rating (15x4mm on FD60S door)
        (
            "Renew 1x 5.2m single-leaf perimeter set (3x 2.1m lengths) of 15x4mm combined intumescent & brush smoke seal.",
            3,
            "FD60S",
        ),
        # Missing rating
        (
            "Renew 1x 5.2m single-leaf perimeter set (3x 2.1m lengths) of 20x4mm combined intumescent & brush smoke seal.",
            3,
            None,
        ),
        # Conflicting cross-section profiles
        (
            "Fit 3x 2.1m lengths of 15x4mm and 20x4mm combined intumescent & brush smoke seal.",
            3,
            "FD30S",
        ),
        # Unexpected multiple lengths (not {2.1, 5.2} or {2.1, 8.4})
        (
            "Fit 3x 2.1m lengths (6.3m total) of 15x4mm combined intumescent & brush smoke seal.",
            3,
            "FD30S",
        ),
        # 'each' / 'per door' rejected
        (
            "Fit 3x 2.1m lengths each of 15x4mm combined intumescent & brush smoke seal.",
            3,
            "FD30S",
        ),
        (
            "Supply and fix 1x 'Fire Door Keep Locked' rigid PVC sign per door.",
            1,
            "FD30S",
        ),
        # Photoluminescent excluded from rigid PVC sign
        (
            "Supply and fix 1x 'Fire Door Keep Locked' rigid PVC photoluminescent sign.",
            1,
            "FD30S",
        ),
        # Deliberately unmapped specs
        ("Replace failing closer with 1x BS EN 1154 EN3-5 overhead rack-and-pinion closer (silver finish).", 1, "FD30S"),
        ("Fit 3mm solid hardwood lipping to head and lock stile.", 1, "FD30S"),
        ("Re-secure loose hardwood glazing beads and renew Pyrostrip 10x2mm intumescent glazing tape.", 1, "FD30S"),
        ("Supply and fit 1x Lorient LAS8001si automatic drop-down acoustic/smoke seal (915mm).", 1, "FD30S"),
        ("Replace letterplate with 1x Certifire BS 476-22 telescopic intumescent letterplate (300x70mm aperture).", 1, "FD30S"),
        ("Replace 3x worn hinges with Grade 13 hinges complete with 1mm intumescent hinge pads.", 3, "FD30S"),
        ("Supply and fix 1x 'Fire Door Keep Shut' BS EN ISO 7010 circular sign (76mm dia).", 1, "FD30S"),
    ],
)
def test_conflicting_missing_and_mismatched_specs_stay_unmapped(desc, qty, rating):
    items, invalid, _ = _norm(desc, qty, rating=rating)
    assert invalid is False
    assert items[0]["part_code"] == "UNMAPPED"


def test_fractional_qty_sets_invalid_qty_and_stays_unmapped():
    items, invalid, _ = _norm(
        "Supply and fix 1x 'Fire Door Keep Locked' rigid PVC sign.",
        1.5,
        rating="FD30S",
    )
    assert invalid is True
    assert items[0]["part_code"] == "UNMAPPED"
    assert items[0]["qty"] is None

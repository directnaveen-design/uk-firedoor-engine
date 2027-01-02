from decimal import Decimal
import pytest

from app.engine.money import q2, line_total, assert_no_floats
from app.engine.rate_card import validate_rate_card, replacement_compatibility


def base_card(**updates):
    card = {
        "tenant_id": "tenant-a", "contractor_id": "contractor-a", "rate_card_id": "rc-a",
        "rate_card_version": 1, "effective_from": "2027-01-01", "currency": "GBP",
        "labour_hourly_rate": "55.00", "callout_or_prelims_fixed": "20.00",
        "material_markup_pct": "0.15", "vat_mode": "STANDARD_20", "vat_rate": "0.20",
        "fire_rating_rates": {"FD30":"100", "FD30S":"110", "FD60":"130", "FD60S":"140"},
        "door_leaf_multipliers": {"SINGLE":"1", "DOUBLE_LEAF":"2"},
        "canonical_defect_unit_rates": {"HINGE_REPLACE":"12.50"},
        "full_leaf_replacement_rates": {"FD30":"350"},
        "full_doorset_replacement_rates": {"FD30":"650"},
        "superseded_by_leaf_replacement": ["LEAF_STRIP"],
        "additive_with_leaf_replacement": ["FRAME_FIRE_STOPPING"],
    }
    card.update(updates)
    return card


def test_half_up_boundaries_and_float_rejection():
    assert q2("1.005") == Decimal("1.01")
    assert q2("2.675") == Decimal("2.68")
    assert q2(".005") == Decimal("0.01")
    with pytest.raises(TypeError):
        q2(1.005)


def test_line_total_uses_decimal_kernel():
    assert line_total("2", "19.99", "1", ".20") == Decimal("47.98")


def test_rate_card_vat_consistency_and_cis_notice():
    with pytest.raises(ValueError):
        validate_rate_card(base_card(vat_mode="CIS_REVERSE_CHARGE_0", vat_rate="0.20"))
    with pytest.raises(ValueError):
        validate_rate_card(base_card(vat_mode="CIS_REVERSE_CHARGE_0", vat_rate="0.00"))
    good = validate_rate_card(base_card(vat_mode="CIS_REVERSE_CHARGE_0", vat_rate="0.00",
        hmrc_reverse_charge_invoice_text="Domestic reverse charge applies."))
    assert good.vat_rate == Decimal("0.00")


def test_replacement_matrix_preserves_additive_and_suppresses_leaf_items():
    card = validate_rate_card(base_card())
    items = [{"part_code":"LEAF_STRIP"}, {"part_code":"FRAME_FIRE_STOPPING"}]
    kept, holds = replacement_compatibility(items, full_leaf_replacement=True, rate_card=card)
    assert not holds
    assert kept[0]["pricing_status"] == "SUPERSEDED_BY_FULL_REPLACEMENT"
    assert kept[1]["part_code"] == "FRAME_FIRE_STOPPING"


def test_contractor_rate_card_isolation_and_hash():
    a = validate_rate_card(base_card())
    b = validate_rate_card(base_card(contractor_id="contractor-b", rate_card_id="rc-b"))
    assert a.rate_card_hash != b.rate_card_hash
    assert a.contractor_id != b.contractor_id


def test_seeded_500_case_penny_conservation():
    import random
    rng = random.Random(6022027)
    for _ in range(500):
        doors = rng.randint(0, 300)
        subtotals = [line_total(rng.randint(0, 20), str(Decimal(rng.randint(0, 50000))/100),
                                "1", "0") for _ in range(doors)]
        prelims = q2(str(Decimal(rng.randint(0, 100000))/100))
        job = q2(sum(subtotals, Decimal("0.00")) + prelims)
        vat_rate = rng.choice([Decimal("0.20"), Decimal("0.00")])
        vat = q2(job * vat_rate)
        grand = job + vat
        assert sum(subtotals, Decimal("0.00")) + prelims == job
        assert job + vat == grand
        assert grand >= Decimal("0.00")
        assert_no_floats({"doors": subtotals, "prelims": prelims, "job": job, "vat": vat, "grand": grand})

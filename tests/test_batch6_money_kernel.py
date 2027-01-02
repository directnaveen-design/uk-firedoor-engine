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


def test_versioned_rate_card_metadata_hash_binding_and_tamper_detection():
    from app.engine.rate_card import RateCardMetadataError, verify_rate_card_metadata

    payload = base_card()
    digest = validate_rate_card(payload).rate_card_hash
    payload["rate_card_hash"] = digest
    rows = [{
        "customer_id": "tenant-a", "canonical_sku": "HINGE_REPLACE",
        "rate_card_id": "rc-a", "rate_card_version": 1, "rate_card_hash": digest,
    }]
    provenance, card = verify_rate_card_metadata(rows, payload, require_versioned=False)
    assert provenance == {
        "rate_card_provenance_status": "VERIFIED",
        "rate_card_id": "rc-a", "rate_card_version": 1, "rate_card_hash": digest,
    }
    assert card is not None and card.rate_card_hash == digest

    tampered = dict(payload)
    tampered["labour_hourly_rate"] = "99.99"
    with pytest.raises(RateCardMetadataError) as exc:
        verify_rate_card_metadata(rows, tampered, require_versioned=False)
    assert exc.value.code == "RATE_CARD_HASH_MISMATCH"


def test_unversioned_rate_card_is_advisory_by_default_and_holds_when_required(monkeypatch):
    from app.engine.rate_card import RateCardMetadataError, verify_rate_card_metadata

    rows = [{"customer_id": "tenant-a", "canonical_sku": "HINGE_REPLACE"}]
    monkeypatch.setenv("REQUIRE_VERSIONED_RATE_CARD", "false")
    provenance, card = verify_rate_card_metadata(rows)
    assert provenance["rate_card_provenance_status"] == "UNVERSIONED_LEGACY"
    assert card is None
    monkeypatch.setenv("REQUIRE_VERSIONED_RATE_CARD", "true")
    with pytest.raises(RateCardMetadataError) as exc:
        verify_rate_card_metadata(rows)
    assert exc.value.code == "RATE_CARD_NOT_FOUND_OR_INVALID"


def test_qs_85_percent_advisory_uses_decimal_and_skips_no_access_replacement_and_unknown_rates():
    from app.engine.rate_card import qs_remedial_outlier_advisories

    card = validate_rate_card(base_card(
        full_leaf_replacement_rates={"FD30": "100.00"},
        full_doorset_replacement_rates={"FD30S": "500.00"},
        door_leaf_multipliers={"SINGLE": "1", "DOUBLE_LEAF": "2"},
    ))
    doors = [
        {"door_id": "A-01", "status": "fail", "rating": "FD30", "leaf_count": 1, "labour_mins": 0,
         "materials": [{"line_total_gbp": "85.01"}, {"line_total_gbp": "0.01"}]},
        {"door_id": "A-02", "status": "no_access", "rating": "FD30", "leaf_count": 1, "labour_mins": 0,
         "materials": [{"line_total_gbp": "99.00"}]},
        {"door_id": "A-03", "status": "fail", "rating": "FD30S", "leaf_count": 1, "labour_mins": 0,
         "required_works": "Replace complete fire doorset",
         "materials": [{"line_total_gbp": "999.00"}]},
        {"door_id": "A-04", "status": "fail", "rating": "FD60", "leaf_count": 1, "labour_mins": 0,
         "materials": [{"line_total_gbp": "999.00"}]},
        {"door_id": "A-05", "status": "fail", "rating": "FD30", "leaf_count": 1, "labour_mins": 60,
         "materials": [{"line_total_gbp": "80.00"}]},
    ]
    warnings = qs_remedial_outlier_advisories(doors, card)
    assert warnings == [{
        "code": "QS_REMEDIAL_EXCEEDS_85_PCT_REPLACEMENT",
        "door_id": "A-01", "minor_remedial_total": "97.77",
        "replacement_reference_cost": "100.00", "ratio_pct": "97.77",
    }, {
        "code": "QS_REMEDIAL_EXCEEDS_85_PCT_REPLACEMENT",
        "door_id": "A-05", "minor_remedial_total": "147.00",
        "replacement_reference_cost": "100.00", "ratio_pct": "147.00",
    }]
    assert doors[0]["advisory_warning"] == warnings[0]


def test_replacement_fail_closed_gates_cover_rating_config_rate_and_overlap():
    from app.engine.rate_card import replacement_fail_closed_holds

    card = validate_rate_card(base_card(
        full_leaf_replacement_rates={"FD30": "350.00"},
        full_doorset_replacement_rates={"FD30": "650.00"},
    ))
    doors = [
        {"door_id": "A-01", "rating": "unknown", "leaf_count": 1,
         "required_works": "Replace complete fire doorset", "materials": []},
        {"door_id": "A-02", "rating": "FD30",
         "required_works": "Replace complete fire doorset", "materials": []},
        {"door_id": "A-03", "rating": "FD60", "leaf_count": 1,
         "required_works": "Replace complete fire doorset", "materials": []},
        {"door_id": "A-04", "rating": "FD30", "leaf_count": 1,
         "required_works": "Replace complete fire doorset",
         "materials": [{"part_code": "DOORSET_FD30_SINGLE"}, {"part_code": "UNKNOWN_COMPONENT"}]},
    ]
    holds = replacement_fail_closed_holds(doors, card)
    by_door = {}
    for hold in holds:
        by_door.setdefault(hold["door_id"], set()).add(hold["code"])
    assert "AMBIGUOUS_FIRE_RATING_FOR_PRICING" in by_door["A-01"]
    assert "AMBIGUOUS_DOOR_LEAF_CONFIG" in by_door["A-02"]
    assert "UNPRICED_DEFECT_RATE_MISSING" in by_door["A-03"]
    assert "REPLACEMENT_OVERLAP_REVIEW" in by_door["A-04"]

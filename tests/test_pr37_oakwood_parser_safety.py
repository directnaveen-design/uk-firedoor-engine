import pytest

from app.engine.deterministic_parser import _door, _header_kind, _table_records
from app.security.pii_scrubber import scrub_text
import main


def test_parser_aliases_rating_and_normalization():
    assert _header_kind("Defects / Remedials") == "defects_remedials"
    assert _header_kind("Defects and Remedials") == "defects_and_remedials"
    assert _header_kind("Surveyor Notes") == "surveyor_notes"
    row = _door({
        "door_id": "fd-08 ", "status": "Fail", "fire_rating": "fd30s",
        "defects_remedials": "Closer defective", "required_action": "Replace closer",
    })
    assert row["door_id"] == "FD-08"
    assert row["rating"] == "FD30S"
    assert row["findings"] == "Closer defective"
    assert row["proposed_action"] == "Replace closer"


def test_blank_explicit_rating_never_uses_door_type():
    row = _door({
        "door_id": "FD-10", "status": "Fail", "rating": "",
        "door_type": "Single Leaf", "findings": "Damage",
    })
    assert row["rating"] is None


def test_door_type_fallback_only_accepts_valid_fire_rating():
    row = _door({"door_id": "FD-08", "status": "Fail", "door_type": "fd30s"})
    assert row["rating"] == "FD30S"
    assert _door({"door_id": "FD-10", "status": "Fail", "door_type": "Double Leaf"})["rating"] is None


def test_continuation_table_reuses_verified_header_map():
    header = ["Door ID", "Status", "Defects / Remedials", "Door Type"]
    first = _table_records([header, ["FD-01", "FAIL", "Closer defective", "FD30S"]])
    second = _table_records([["FD-02", "FAIL", "Hinge defect", "FD60S"]], [
        "door_id", "status", "defects_remedials", "door_type"
    ])
    assert first and second
    assert second[0]["door_id"] == "FD-02"
    assert second[0]["defects_remedials"] == "Hinge defect"


def test_recursive_scrubber_preserves_door_id_rating_and_standards():
    raw = "FD-04 FD30S BS 8214:2026 EN 1634-1 Resident: Jane Example; elderly resident uses wheelchair."
    safe = scrub_text(raw)
    assert "FD-04" in safe and "FD30S" in safe
    assert "BS 8214:2026" in safe and "EN 1634-1" in safe
    assert "Jane Example" not in safe
    assert "elderly" not in safe and "wheelchair" not in safe


def test_phone_redaction_and_pass_defect_contradiction_forces_unpriced_hold():
    safe = scrub_text("FD-06 contact 07700 900123 or +44 7700 900123")
    assert "07700" not in safe and "+44 7700" not in safe
    assert "[REDACTED_PHONE]" in safe
    failed, passed, *_rest, warnings = main.process_extracted_doors([{
        "door_id": "FD-15", "floor": "Level 1", "rating": "FD30S",
        "status": "pass", "findings": "Smoke seal missing",
        "required_works": "Replace smoke seal", "materials": [],
    }])
    assert not passed
    assert len(failed) == 1
    assert failed[0]["is_unmapped"] is True
    assert any("PASS_STATUS_DEFECT_CONTRADICTION" in warning for warning in warnings)


def test_twenty_raw_rows_deduplicate_to_nineteen_unique_doors():
    raw = [{
        "door_id": f"FD-{index:02d}", "floor": "Ground", "rating": "FD30S",
        "status": "fail", "findings": f"Defect {index}",
        "required_works": f"Review action {index}", "materials": [],
    } for index in range(1, 20)]
    raw.append(dict(raw[0]))
    failed, passed, no_access, not_inspected, excluded, warnings = main.process_extracted_doors(raw)
    assert len(failed) + len(passed) + len(no_access) + len(not_inspected) + len(excluded) == 19

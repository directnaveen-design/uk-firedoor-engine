import pytest

from app.engine.deterministic_parser import _door, _header_kind, _table_records, parse_pdf_bytes, has_pass_status_defect_contradiction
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


def test_fd10_blank_rating_holds_through_full_pipeline():
    failed, passed, *_rest, warnings = main.process_extracted_doors([{
        "door_id": "FD-10", "status": "FAIL", "rating": "",
        "door_type": "Single Leaf", "findings": "Hinge damaged",
        "required_works": "Replace hinge", "materials": [],
    }])
    assert len(failed) == 1 and not passed
    assert failed[0]["rating"] == "Unknown"
    assert failed[0]["is_unmapped"] is True
    assert failed[0]["total_parts_gbp"] is None
    assert any("fire rating missing" in warning for warning in warnings)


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
    raw = "FD-04 FD30S BS 8214:2026 EN 1634-1 Mrs. Alex Sample; Dr Robin McKay; 07700 900123; +44 7700 900123; elderly resident uses wheelchair. Flat 4 Entrance; Ground Floor Lobby; Boiler Room; Stairwell Core A; Oakwood Court."
    safe = scrub_text(raw)
    assert "FD-04" in safe and "FD30S" in safe
    assert "BS 8214:2026" in safe and "EN 1634-1" in safe
    assert "Alex Sample" not in safe and "Robin McKay" not in safe
    assert "07700" not in safe and "+44 7700" not in safe
    assert "elderly" not in safe and "wheelchair" not in safe
    for location in ("Flat 4 Entrance", "Ground Floor Lobby", "Boiler Room", "Stairwell Core A", "Oakwood Court"):
        assert location in safe


def test_phone_redaction_and_pass_defect_contradiction_forces_unpriced_hold():
    safe = scrub_text("FD-06 contact 07700 900123 or +44 7700 900123")
    assert "07700" not in safe and "+44 7700" not in safe
    assert "[REDACTED_PHONE]" in safe
    failed, passed, *_rest, warnings = main.process_extracted_doors([{
        "door_id": "FD-15", "floor": "Level 1", "rating": "FD30S",
        "status": "pass", "findings": "Door fails to latch into frame; 9mm top gap; closer arm disconnected",
        "required_works": "Door fails to latch into frame; 9mm top gap; closer arm disconnected", "materials": [],
    }])
    assert not passed
    assert len(failed) == 1
    assert failed[0]["is_unmapped"] is True
    assert any("PASS_STATUS_DEFECT_CONTRADICTION" in warning for warning in warnings)
    standalone_failed, standalone_passed, *_ = main.process_extracted_doors([{
        "door_id": "FD-16", "status": "PASS", "findings": "9mm top gap", "rating": "FD30S",
    }])
    assert len(standalone_failed) == 1 and not standalone_passed
    assert standalone_failed[0]["is_unmapped"] is True


def test_twenty_raw_rows_deduplicate_to_nineteen_unique_doors():
    raw = [{
        "door_id": f"FD-{index:02d}", "floor": "Ground", "rating": "FD30S",
        "status": "fail", "findings": f"Defect {index}",
        "required_works": f"Review action {index}", "materials": [],
    } for index in range(1, 20)]
    raw.append(dict(raw[0]))
    failed, passed, no_access, not_inspected, excluded, warnings = main.process_extracted_doors(raw)
    assert len(failed) + len(passed) + len(no_access) + len(not_inspected) + len(excluded) == 19

def test_pass_gap_measurements_are_context_sensitive():
    for note in ("Gaps 2.5mm all round", "gaps within 3mm tolerance", "None - compliant to BS 8214:2026", "No defects found", "Compliant", "N/A"):
        assert not has_pass_status_defect_contradiction(note), note
    assert has_pass_status_defect_contradiction("9mm top gap")
    assert has_pass_status_defect_contradiction("10mm bottom gap")
    assert not has_pass_status_defect_contradiction("9mm bottom gap")
    assert not has_pass_status_defect_contradiction("9mm top gap within tolerance")
    assert has_pass_status_defect_contradiction("None - compliant to BS 8214:2026; 9mm top gap")


def test_parser_pass_contradiction_is_reviewed_but_clean_pass_is_not():
    contradictory = _door({
        "door_id": "FD-15", "status": "PASS",
        "defects_remedials": "Smoke seal missing",
        "surveyor_notes": "Replace seal",
    })
    clean = _door({
        "door_id": "FD-02", "status": "PASS",
        "defects_remedials": "None - compliant to BS 8214:2026",
        "surveyor_notes": "Gaps 2.5mm all round",
    })
    assert contradictory["status"] == "fail"
    assert contradictory["_review_reason"] == "PASS_STATUS_DEFECT_CONTRADICTION"
    assert clean["status"] == "pass"
    assert clean["_review_reason"] is None
    clean14 = _door({"door_id": "FD-14", "status": "PASS", "findings": "No defects found"})
    assert clean14["status"] == "pass" and clean14["_review_reason"] is None
    assert _door({"door_id": "FD-15", "status": "PASS", "findings": "9mm top gap"})["_review_reason"] == "PASS_STATUS_DEFECT_CONTRADICTION"


@pytest.mark.parametrize("door_id,action", [
    ("FD-09", "fin seal"),
    ("FD-11", "Replace several components as necessary"),
    ("FD-12", "Bespoke replacement; primary test evidence required"),
])
def test_unmapped_or_unquantified_actions_remain_unpriced(door_id, action):
    failed, *_rest = main.process_extracted_doors([{
        "door_id": door_id, "floor": "Level 1", "rating": "FD30S",
        "status": "fail", "findings": action, "required_works": action,
        "materials": [{"part_code": "UNMAPPED", "qty": None, "custom_description": action}],
    }])
    assert len(failed) == 1
    assert failed[0]["is_unmapped"] is True
    assert failed[0]["total_parts_gbp"] is None
    assert failed[0]["unit_cost_gbp"] is None

def test_clean_pass_and_no_access_statuses_are_preserved():
    failed, passed, no_access, not_inspected, excluded, warnings = main.process_extracted_doors([
        {"door_id": "FD-02", "status": "pass", "defects_remedials": "None - compliant to BS 8214:2026",
         "notes": "Gaps 2.5mm all round", "rating": "FD30S"},
        {"door_id": "FD-14", "status": "pass", "findings": "Compliant",
         "required_works": "N/A", "rating": "FD30"},
        {"door_id": "FD-03", "status": "no_access", "findings": "No access", "rating": "FD30S"},
    ])
    assert not failed
    assert {row["door_id"] for row in passed} == {"FD-02", "FD-14"}
    assert [row["door_id"] for row in no_access] == ["FD-03"]


def test_pdf_site_and_client_end_user_metadata_are_cleaned():
    import io
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Table
    from reportlab.lib.styles import getSampleStyleSheet

    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    story = [
        Paragraph("Door Schedule", styles["Normal"]),
        Paragraph("Project: [TEST]. Oakwood House", styles["Normal"]),
        Paragraph("Client / End-User: Example Estates", styles["Normal"]),
        Table([
            ["Door ID", "Status", "Defects / Remedials", "Door Type"],
            ["FD-01", "PASS", "No defects found", "FD30S"],
        ]),
    ]
    doc.build(story)
    parsed = parse_pdf_bytes(output.getvalue())
    assert parsed["site_name"] == "Oakwood House"
    assert parsed["end_client_name"] == "Example Estates"

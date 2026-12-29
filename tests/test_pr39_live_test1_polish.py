from __future__ import annotations

import asyncio
import re

from app.ops.intelligence import answer_ops_question
from app.security.pii_scrubber import scrub_text
from generators import stage1_boundary_text
from main import extract_building_name, extract_jurisdiction, summarize_door_ids


def test_tenant_technical_labels_are_not_person_redactions_but_real_labelled_names_are():
    technical = "tenant-level tenant-id tenant-scoped tenant-specific"
    assert scrub_text(technical) == technical
    assert scrub_text("Tenant: Synthetic Resident") == "Tenant: [REDACTED_PERSON]"
    assert scrub_text("Mrs. Synthetic Resident") == "[REDACTED_PERSON]"


def test_empty_ask_returns_usage_hint_without_unavailable_metric_noise():
    text, _keyboard = asyncio.run(answer_ops_question(None, "   "))
    assert "Usage:" in text
    assert "/ask your question" in text
    assert "No verified matching records" not in text
    assert "schema_pending_metric" not in text


def test_door_id_summary_never_cuts_an_identifier_mid_token():
    door_ids = [f"FD-{number:02d}" for number in range(1, 20)]
    summary = summarize_door_ids(door_ids, max_items=18)
    assert "FD-18" in summary
    assert "FD-19" not in summary
    assert "(+1 more)" in summary
    full_summary = summarize_door_ids(door_ids, max_items=19)
    assert "FD-19" in full_summary
    assert not re.search(r"(?:^|,\s)FD(?:,|$)", summary + full_summary)


def test_subject_wrapper_is_reduced_to_clean_building_name():
    subject = "New Fire Door Survey for Stage 1 Estimate — Oakwood Court, Manchester (TEST-TA1-OAKWOOD-001)"
    assert extract_building_name(None, subject) == "Oakwood Court, Manchester"


def test_body_site_name_and_postcode_is_reduced_to_clean_building_name():
    body = "Site Name & Postcode: Oakwood Court, Manchester, M14 5AB\nSurvey type: Fire doors"
    assert extract_building_name(None, "New Fire Door Survey — Generic Site", body) == "Oakwood Court, Manchester"


def test_test_prefix_stripping_and_plain_subject_fallback_are_preserved():
    assert extract_building_name(None, "[TEST]. Oakwood Court") == "Oakwood Court"
    assert extract_building_name(None, "Oakwood Court") == "Oakwood Court"


def test_jurisdiction_detection_defaults_to_england_and_wales_and_recognizes_ni():
    assert extract_jurisdiction("Site: Example") == "England & Wales"
    assert extract_jurisdiction("Jurisdiction: Scotland") == "Scotland"
    assert extract_jurisdiction("Jurisdiction: NI") == "Northern Ireland"


def test_disclaimer_uses_bsa_for_england_and_wales_but_not_scotland_or_ni():
    assert "Building Safety Act 2022" in stage1_boundary_text()
    assert "Building Safety Act 2022" in stage1_boundary_text("England")
    assert "Building Safety Act 2022" not in stage1_boundary_text("Scotland")
    assert "Building Safety Act 2022" not in stage1_boundary_text("Northern Ireland")
    assert "applicable national framework" in stage1_boundary_text("NI")

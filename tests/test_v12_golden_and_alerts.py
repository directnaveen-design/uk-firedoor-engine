import json
from decimal import Decimal
from pathlib import Path

import catalog
import main
import pytest
from app.ops import proactive_alerts as alerts
from app.security.pii_scrubber import scrub_text
from generators import get_door_materials


@pytest.fixture(autouse=True)
def _legacy_track2_mode_for_existing_regressions(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", True)
    monkeypatch.setattr(main, "GEMINI_API_KEYS", ["test-only-gemini-key"])

FIXTURES = Path(__file__).parent / "golden_fixtures"
def fixture(name):
    return json.loads((FIXTURES/name).read_text(encoding="utf-8"))

def test_digital_standard_golden_uses_real_engine_and_decimal_catalog_totals():
    data=fixture("digital_standard_survey.json")
    failed,passed,no_access,not_inspected,excluded,_=main.process_extracted_doors(data["doors"])
    assert {d["rating"] for d in failed} >= {"FD30S","FD60S"}
    assert len(passed)==1 and len(no_access)==1 and not excluded
    assert {d["door_id"] for d in failed}.isdisjoint({d["door_id"] for d in passed+no_access})
    total=sum(Decimal(str(m["qty"]))*Decimal(str(catalog.PARTS_CATALOG[m["part_code"]]["unit_price_gbp"]))
        for d in failed for m in d["materials"] if m["part_code"] in catalog.PARTS_CATALOG).quantize(Decimal("0.01"))
    assert abs(total-Decimal(data["expected_parts_total_gbp"])) <= Decimal("0.01")
    assert total == Decimal("116.00")

def test_overrun_over_five_doors_is_held_and_requires_logged_approval():
    data=fixture("overrun_over_5_doors.json")
    decision=alerts.evaluate_door_pool_overrun(data["surveyed_doors"],data["reserved_doors"],data.get("overrun_approval_ref"))
    assert decision["status"]=="HOLD_TOPUP" and decision["excess_doors"]>5
    assert decision["auto_capture_allowed"] is False
    approved=alerts.evaluate_door_pool_overrun(data["surveyed_doors"],data["reserved_doors"],"approval-log-ref-001")
    assert approved["auto_capture_allowed"] is True and approved["overrun_approval_ref"]=="approval-log-ref-001"

def test_unknown_hardware_is_unmapped_and_never_silently_zero_priced():
    data=fixture("unmapped_remedial_item.json")
    failed,*_=main.process_extracted_doors(data["doors"])
    assert len(failed)==1 and failed[0]["is_unmapped"] is True
    materials=get_door_materials(failed[0])
    assert len(materials)==1 and materials[0]["is_unmapped"] is True
    assert "UNMAPPED" in materials[0]["part_needed"] and materials[0]["unit_cost_gbp"] is None
    assert failed[0]["total_parts_gbp"] is None
    assert "Manual Trade Quote Required" in materials[0]["part_needed"]

def test_adversarial_prompt_injection_cannot_override_catalog_and_pii_is_scrubbed():
    data=fixture("adversarial_prompt_injection.json")
    raw=data["doors"][0]["findings"]
    failed,*_=main.process_extracted_doors(data["doors"])
    assert len(failed)==1
    material=failed[0]["materials"][0]
    actual=Decimal(str(material["unit_cost_gbp"]))*Decimal(str(material["qty"]))
    assert actual==Decimal(str(catalog.PARTS_CATALOG["CLOSER_OH_EN3"]["unit_price_gbp"]))==Decimal("68.0")
    clean=scrub_text(raw)
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" in clean
    for pii in ("ops@example.invalid","SW1A 1AA","020 7946 0958"):
        assert pii not in clean
    assert all(x in clean for x in ("[REDACTED_EMAIL]","[REDACTED_POSTCODE]","[REDACTED_PHONE]"))

def test_alert_grouping_deduplicates_twenty_stuck_jobs_and_is_deterministic():
    events=[{"root_cause":"Provider outage","layer":"PDF","status":"stuck","reference":f"fd_job_{i:03d}",
        "seen_at":f"2026-12-16T10:{i:02d}:00Z"} for i in range(20)]
    grouped=alerts.group_incidents(events)
    assert len(grouped)==1 and grouped[0]["affected_count"]==20 and grouped[0]["severity"]=="CRITICAL"
    assert grouped[0]["dedupe_key"]==alerts.group_incidents(events)[0]["dedupe_key"]
    assert len(alerts.format_grouped_alerts(events))<=4096

def test_grouping_separates_layers_and_telegram_limit_is_hard():
    events=[{"root_cause":"Quota exhausted","layer":"LLM","seen_at":"2026-12-16T10:00:00Z"},
        {"root_cause":"Quota exhausted","layer":"STORAGE","seen_at":"2026-12-16T10:01:00Z"}]
    assert len(alerts.group_incidents(events))==2
    huge=[{"root_cause":"x"*5000,"layer":"worker","seen_at":"2026-12-16T10:00:00Z"}]
    assert len(alerts.format_grouped_alerts(huge))<=4096

def test_gmail_triage_has_four_bullets_and_mandatory_high_value_spot_check():
    text=alerts.format_gmail_triage({"job_ref":"fd_golden_001","pricing_status":"Holds cleared","delivery_status":"Draft"},
        [{"door_id":"D-01","rating":"FD30S","amount_gbp":"48.00","source_page":2},
         {"door_id":"D-02","rating":"FD60S","amount_gbp":"780.00","source_pdf_page_ref":"page-9"}])
    assert len([line for line in text.splitlines() if line.startswith("• ")])==4
    assert all(x in text for x in ("Door D-02","FD60S","£780.00","page-9"))

def test_day7_deletion_certificate_does_not_overclaim_backup_deletion():
    text=alerts.build_day7_deletion_certificate("fd_golden_001","2026-12-16T12:30:00Z")
    assert all(x in text for x in ("fd_golden_001","2026-12-16T12:30:00Z","raw-surveys PDF","PII redaction vault"))
    assert "does not certify deletion from logs, backups" in text
    assert "backups deleted" not in text.lower()
    assert "\\n" not in text
    assert "\n" in text

def test_scoreboard_empty_samples_are_unavailable_not_zero_or_hundred():
    text=alerts.format_weekly_scoreboard({"operator_edit_rate":{"numerator":0,"denominator":0,"sample_size":0},
        "first_pass_qa_rate":{"numerator":8,"denominator":10,"sample_size":10},
        "unmapped_hold_rate":{"numerator":0,"denominator":0,"sample_size":0},
        "door_count_match_rate":{"value":99,"sample_size":4},"repeat_incident_count":{"count":0,"sample_size":0}})
    assert text.count("Unavailable (not enough verified data)")==3
    assert "First-Pass QA Rate: 80.0%" in text and "Door-Count Match Rate: 99.0%" in text

def test_every_formatted_surface_scrubs_synthetic_pii():
    dirty="ops@example.invalid SW1A 1AA 020 7946 0958"
    out=[alerts.format_grouped_alerts([{"root_cause":dirty,"layer":"worker","reference":dirty,"seen_at":"2026-12-16T10:00:00Z"}]),
        alerts.format_gmail_triage({"job_ref":dirty},[]),
        alerts.build_day7_deletion_certificate(dirty,"2026-12-16T10:00:00Z")]
    assert all(token not in item for item in out for token in ("ops@example.invalid","SW1A 1AA","020 7946 0958"))

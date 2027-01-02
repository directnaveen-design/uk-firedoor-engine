from __future__ import annotations

import ast
import copy
import hashlib
import random
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.engine.confusion_ledger import build_confusion_ledger, verify_confusion_ledger
from app.engine.confirmation_slip import generate_confirmation_slip, render_confirmation_slip
from app.engine.override_engine import (
    ConfirmationEvent,
    OverrideRejected,
    ReleaseAuthorizationError,
    apply_override_patch,
    compute_snapshot_hash,
    verify_release_authorization,
)


def _zero_error_job():
    return {
        "job_ref": "FD-2027-001",
        "job_id": "FD-2027-001",
        "contractor_name": "North Borough Fire Doors Ltd",
        "survey_file_name": "Block-A-survey.pdf",
        "survey_bytes": b"synthetic survey source; immutable test bytes",
        "revision_number": 0,
        "rate_card_version": None,
        "survey_date": "Survey undertaken 02/01/2027",
        "doors": [{
            "door_id": "D-01",
            "location": "Floor 1",
            "fire_rating": "FD30S",
            "status": "PASS",
            "action_code": "",
            "line_total_gbp": "0.00",
        }],
        "door_census": {
            "total_doors_detected": 1,
            "compliant": 1,
            "remedial": 0,
            "full_replacement": 0,
            "no_access": 0,
            "flagged_excluded": 0,
        },
        "financial_summary": {
            "subtotal_gbp": "0.00",
            "prelims_gbp": "0.00",
            "vat_mode": "STANDARD_20",
            "vat_amount_gbp": "0.00",
            "grand_total_gbp": "0.00",
        },
    }


def _rate_card(contractor_id="contractor-A"):
    return {
        "contractor_id": contractor_id,
        "version": "RC-2027.01",
        "active": True,
        "status": "ACTIVE",
        "actions": [
            {
                "action_code": "HINGE_REPAIR",
                "active": True,
                "confirmed_at": "2027-01-01T10:00:00Z",
                "unit_material_rate_gbp": "10.00",
                "labour_minutes": 10,
            },
            {
                "action_code": "LOCK_REPAIR",
                "active": True,
                "confirmed_at": "2027-01-01T10:00:00Z",
                "unit_material_rate_gbp": "15.00",
                "labour_minutes": 15,
            },
            {
                "action_code": "FULL_REPLACE",
                "active": True,
                "confirmed_at": "2027-01-01T10:00:00Z",
                "unit_material_rate_gbp": "900.00",
                "labour_minutes": 60,
            },
        ],
    }


def _base_job():
    door = {
        "building_or_block": "Block A",
        "floor_or_location": "Floor 1",
        "door_id": "D-01",
        "status": "FAIL",
        "compliance_status": "FAIL",
        "action_code": "FULL_REPLACE",
        "remedial_actions": ["FULL_REPLACE"],
        "billable_amount_gbp": "960.00",
        "charges_verified": True,
        "source_file": "survey.pdf",
        "page_or_row_ref": "Page 4",
        "raw_source_snippet": "Door D-01 is beyond economical repair; full replacement required.",
        "fire_rating": "FD30S",
        "location": "Floor 1",
    }
    line = {
        "line_id": "L-FULL-1",
        "door_id": "D-01",
        "quantity": "1",
        "unit_rate": "960.00",
        "billable": True,
        "verified": True,
    }
    return {
        "job_id": "FD-OVR-001",
        "contractor_id": "contractor-A",
        "contractor_name": "North Borough Fire Doors Ltd",
        "survey_file_name": "survey.pdf",
        "survey_sha256": hashlib.sha256(b"immutable-survey").hexdigest(),
        "survey_date": "02/01/2027",
        "parsed_snapshot": {"doors": [door], "defects": []},
        "financial_inputs": {
            "lines": [line],
            "prelims_gbp": "100.00",
            "vat_rate": "0.20",
            "vat_mode": "STANDARD_20",
            "labour_hourly_rate": "50.00",
        },
        "financial_outputs": {
            "line_totals": {"L-FULL-1": "960.00"},
            "door_subtotals": {"D01": "960.00"},
            "prelims_gbp": "100.00",
            "job_subtotal_gbp": "1060.00",
            "vat_total_gbp": "212.00",
            "grand_total_gbp": "1272.00",
        },
        "job_rate_parameters": {"labour_hourly_rate": "50.00", "vat_mode": "STANDARD_20"},
        "rate_card_version": "RC-2027.01",
        "revision_number": 0,
        "rate_card": _rate_card(),
        "release_state": "DRAFT",
        "confirmation_event": {
            "contractor_id": "contractor-A",
            "slip_hash": "a" * 64,
            "confirmed_at_utc": "2027-01-02T10:00:00Z",
        },
        "slip_hash": "a" * 64,
        "admin_review_clear_audit": [],
        "advisory_warnings": [],
    }


def _patch(state, *, key="override-001", operations=None, contractor_id="contractor-A"):
    return {
        "job_id": state["job_id"],
        "contractor_id": contractor_id,
        "expected_base_snapshot_hash": compute_snapshot_hash(state),
        "idempotency_key": key,
        "operator_id": "operator-17",
        "contractor_confirmation_ref": "EMAIL-THREAD-2027-001",
        "timestamp_utc": "2027-01-02T12:00:00Z",
        "operations": operations or [
            {
                "type": "SET_DOOR_ACTION",
                "door_id": "D-01",
                "action_code": "HINGE_REPAIR",
                "reason": "Contractor confirmed the leaf is serviceable; full replacement is unnecessary.",
            },
            {
                "type": "OVERRIDE_JOB_RATE_PARAM",
                "field": "labour_hourly_rate",
                "value": "60.00",
                "reason": "Apply the contractor's confirmed hourly labour rate.",
            },
        ],
    }


def _apply_valid(state, *, key="override-001"):
    return apply_override_patch(state, _patch(state, key=key), rate_card=_rate_card())


def test_01_zero_error_always_generates_pdf_and_message_from_one_slip_payload(tmp_path):
    job = _zero_error_job()
    artifacts = generate_confirmation_slip(
        job,
        tmp_path,
        now=datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc),
    )
    pdf_path = Path(artifacts.pdf_path)
    message_path = Path(artifacts.message_path)
    assert pdf_path.is_file() and message_path.is_file()
    assert artifacts.pdf_bytes.startswith(b"%PDF-")
    assert message_path.read_bytes().decode("utf-8") == artifacts.message_text
    assert artifacts.payload["rate_card_version"] == "UNVERSIONED_LEGACY"
    assert artifacts.payload["uk_date"] == "02/01/2027"
    assert artifacts.payload["door_census"] == {
        "total_doors_detected": 1, "compliant": 1, "remedial": 0,
        "full_replacement": 0, "no_access": 0, "flagged_excluded": 0,
    }
    assert artifacts.payload["slip_code"] in artifacts.message_text
    assert artifacts.payload["slip_hash"] in artifacts.message_text
    assert "0 Flagged / Excluded" in artifacts.message_text
    assert "0 No Access" in artifacts.message_text
    assert "Asbestos" in artifacts.message_text
    assert "30 days" in artifacts.message_text
    assert "Automated verification found 0 discrepancies across all 1 doors." in artifacts.message_text

    # Use PyMuPDF when it is available in the runner. The pinned project
    # dependencies include pypdf, so the same real PDF bytes are still parsed
    # and checked in clean CI images where optional PyMuPDF is not installed.
    try:
        import fitz
    except ImportError:
        from pypdf import PdfReader
        from io import BytesIO
        extracted = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(artifacts.pdf_bytes)).pages)
    else:
        document = fitz.open(stream=artifacts.pdf_bytes, filetype="pdf")
        try:
            extracted = "\n".join(page.get_text() for page in document)
            assert document.page_count >= 1
        finally:
            document.close()
    assert "£" in extracted
    assert "02/01/2027" in extracted
    assert "0" in extracted
    assert artifacts.payload["slip_code"] in extracted
    assert artifacts.payload["slip_hash"] in extracted


def test_02_confusion_ledger_collects_all_hold_and_advisory_classes_with_evidence():
    ledger = build_confusion_ledger(
        holds=[{
            "door_id": "D-01", "location": "Floor 1", "source_file": "survey.pdf",
            "page_or_row_ref": "Page 4", "raw_source_text": "Tenant contact: person@example.com",
            "engine_doubt_reason": "Conflicting replacement evidence.",
        }],
        advisory_warnings=[{
            "door_id": "D-02", "source_file": "survey.pdf", "page_or_row_ref": "Page 5",
            "raw_source_text": "Check smoke seal detail.", "reason": "Advisory verification required.",
        }],
        no_access_doors=[{
            "door_id": "D-03", "source_file": "survey.pdf", "page_or_row_ref": "Page 6",
            "raw_source_snippet": "Door locked; no access.",
        }],
        excluded_doors=[{
            "door_id": "D-04", "source_file": "survey.xlsx", "page_or_row_ref": "Row 8",
            "raw_source_snippet": "Contractor excluded this door from scope.",
        }],
        replacement_overlap_decisions=[{
            "door_id": "D-05", "source_file": "survey.pdf", "page_or_row_ref": "Page 9",
            "raw_source_snippet": "Replace doorset or repair hinges; do not double count.",
        }],
        pricing_assumptions=[{
            "door_id": "D-06", "source_file": "rates.xlsx", "page_or_row_ref": "Row 12",
            "raw_source_snippet": "Prelims assumed at fixed amount.", "reason": "Prelims need written approval.",
        }],
    )
    assert verify_confusion_ledger(ledger)
    assert len(ledger.entries) == 6
    assert len(ledger.ledger_hash) == 64
    no_access = next(entry for entry in ledger.entries if entry["category"] == "NO_ACCESS")
    assert no_access["source_page_or_row"] == "Page 6"
    assert no_access["raw_source_text"] == "Door locked; no access."
    assert "re-attendance" in no_access["suggested_contractor_question"].lower()
    assert all(entry["default_engine_stance"].startswith("DO_NOT_PRICE_OR_RELEASE") for entry in ledger.entries)
    hold_entry = next(entry for entry in ledger.entries if entry["category"] == "HARD_HOLD")
    assert "[REDACTED_EMAIL]" in hold_entry["raw_source_text"]


def test_03_valid_override_reprices_runs_real_gate_bumps_revision_and_invalidates_confirmation():
    before = _base_job()
    original = copy.deepcopy(before)
    result = _apply_valid(before)
    assert result.accepted is True
    assert result.status == "APPLIED"
    assert result.reconciliation_report.passed is True
    assert result.reconciliation_report.blocking_failures == ()
    assert result.job_state["revision_number"] == 1
    assert result.job_state["confirmation_event"] is None
    assert result.job_state["slip_hash"] != original["slip_hash"]
    assert result.job_state["parsed_snapshot"]["doors"][0]["action_code"] == "HINGE_REPAIR"
    assert result.job_state["financial_inputs"]["lines"][0]["unit_rate"] == "20.00"
    assert result.job_state["financial_outputs"]["line_totals"][result.job_state["financial_inputs"]["lines"][0]["line_id"]] == "20.00"
    assert result.job_state["financial_outputs"]["grand_total_gbp"] == "144.00"
    assert len(result.job_state["admin_review_clear_audit"]) == 1
    audit = result.job_state["admin_review_clear_audit"][0]
    assert audit["actor"] == "operator-17"
    assert audit["before_after_diff"]["revision_before"] == 0
    assert audit["before_after_diff"]["revision_after"] == 1
    assert audit["before_after_diff"]["prior_slip_hash"] == original["slip_hash"]
    assert audit["before_after_diff"]["new_slip_hash"] == result.job_state["slip_hash"]
    assert result.confirmation_slip.slip_hash == result.job_state["slip_hash"]
    assert before == original  # caller-owned prior revision is untouched


def test_04_stale_tenant_idempotency_validation_and_math_failures_do_not_corrupt_prior_state():
    state = _base_job()
    unchanged = copy.deepcopy(state)
    stale = _patch(state)
    stale["expected_base_snapshot_hash"] = "0" * 64
    with pytest.raises(OverrideRejected) as stale_error:
        apply_override_patch(state, stale, rate_card=_rate_card())
    assert stale_error.value.code == "STALE_OVERRIDE_BASE_HASH"
    assert state == unchanged

    cross_tenant = _patch(state, contractor_id="contractor-B")
    with pytest.raises(OverrideRejected) as tenant_error:
        apply_override_patch(state, cross_tenant, rate_card=_rate_card("contractor-B"))
    assert tenant_error.value.code == "TENANT_MISMATCH"
    assert state == unchanged

    applied = _apply_valid(state)
    replay = apply_override_patch(applied.job_state, _patch(state), rate_card=_rate_card())
    assert replay.idempotency_replay is True
    assert replay.status == "IDEMPOTENT_REPLAY"
    assert replay.job_state["revision_number"] == 1
    assert len(replay.job_state["admin_review_clear_audit"]) == 1

    invalid = _patch(state, key="invalid-action", operations=[{
        "type": "SET_DOOR_ACTION", "door_id": "D-01", "action_code": "UNKNOWN_REPAIR",
        "reason": "Attempt a code absent from the active contractor rate card.",
    }])
    with pytest.raises(OverrideRejected):
        apply_override_patch(state, invalid, rate_card=_rate_card())
    assert state == unchanged

    broken_math = _patch(state, key="broken-math", operations=[{
        "type": "OVERRIDE_JOB_RATE_PARAM", "field": "labour_hourly_rate",
        "value": "NaN", "reason": "Deliberately invalid rate to prove rollback.",
    }])
    with pytest.raises((OverrideRejected, ValueError, TypeError)):
        apply_override_patch(state, broken_math, rate_card=_rate_card())
    assert state == unchanged

    raw_float = _patch(state, key="float-money", operations=[{
        "type": "OVERRIDE_JOB_RATE_PARAM", "field": "labour_hourly_rate",
        "value": 60.0, "reason": "Raw floats must never enter GBP pricing.",
    }])
    with pytest.raises(OverrideRejected, match="Raw float"):
        apply_override_patch(state, raw_float, rate_card=_rate_card())
    assert state == unchanged


def test_05_release_is_blocked_for_old_hash_wrong_tenant_or_holds_and_allows_current_confirmation():
    result = _apply_valid(_base_job())
    state = result.job_state
    report = result.reconciliation_report
    current = ConfirmationEvent(
        contractor_id="contractor-A",
        slip_hash=state["slip_hash"],
        confirmed_at_utc="2027-01-02T12:30:00Z",
        confirmation_ref="CONFIRMED FD-123",
    )
    old = ConfirmationEvent(
        contractor_id="contractor-A",
        slip_hash="b" * 64,
        confirmed_at_utc="2027-01-02T12:30:00Z",
        confirmation_ref="OLD-SLIP",
    )
    with pytest.raises(ReleaseAuthorizationError, match="STALE_CONFIRMATION_SLIP_HASH"):
        verify_release_authorization(state, old, report, 0)
    wrong_tenant = ConfirmationEvent(
        contractor_id="contractor-B",
        slip_hash=state["slip_hash"],
        confirmed_at_utc="2027-01-02T12:30:00Z",
        confirmation_ref="WRONG-TENANT",
    )
    with pytest.raises(ReleaseAuthorizationError, match="TENANT_MISMATCH"):
        verify_release_authorization(state, wrong_tenant, report, 0)
    with pytest.raises(ReleaseAuthorizationError, match="UNRESOLVED_BLOCKING_HOLDS"):
        verify_release_authorization(state, current, report, 1)
    assert verify_release_authorization(state, current, report, 0) is True


def test_06_randomized_multi_revision_overrides_preserve_census_and_exact_decimal_totals():
    rng = random.Random(8217)
    state = _base_job()
    card = _rate_card()
    for revision in range(1, 9):
        action = rng.choice(["HINGE_REPAIR", "LOCK_REPAIR", "FULL_REPLACE"])
        hourly = rng.choice(["55.00", "60.00", "65.00", "72.50"])
        patch = _patch(
            state,
            key=f"random-revision-{revision}",
            operations=[
                {
                    "type": "SET_DOOR_ACTION",
                    "door_id": "D-01",
                    "action_code": action,
                    "reason": f"Randomized deterministic test revision {revision} action selection.",
                },
                {
                    "type": "OVERRIDE_JOB_RATE_PARAM",
                    "field": "labour_hourly_rate",
                    "value": hourly,
                    "reason": f"Randomized test revision {revision} labour rate.",
                },
            ],
        )
        result = apply_override_patch(state, patch, rate_card=card)
        state = result.job_state
        assert result.reconciliation_report.passed
        assert state["revision_number"] == revision
        assert result.reconciliation_report.census_summary["parsed_count"] == 1
        assert result.reconciliation_report.census_summary["output_count"] == 1
        expected_line = state["financial_outputs"]["line_totals"][state["financial_inputs"]["lines"][0]["line_id"]]
        assert state["financial_outputs"]["door_subtotals"]["D01"] == expected_line
        expected_subtotal = Decimal(expected_line) + Decimal(state["financial_outputs"]["prelims_gbp"])
        assert Decimal(state["financial_outputs"]["job_subtotal_gbp"]) == expected_subtotal
        expected_vat = (expected_subtotal * Decimal(state["financial_inputs"]["vat_rate"])).quantize(Decimal("0.01"))
        assert Decimal(state["financial_outputs"]["vat_total_gbp"]) == expected_vat
        assert Decimal(state["financial_outputs"]["grand_total_gbp"]) == expected_subtotal + expected_vat
        assert result.confirmation_slip.payload["door_census"]["total_doors_detected"] == 1


def test_ast_guard_all_new_batch8_modules_forbid_bare_except_float_calls_and_float_arithmetic():
    root = Path(__file__).resolve().parents[1]
    targets = [
        root / "app" / "engine" / "confusion_ledger.py",
        root / "app" / "engine" / "confirmation_slip.py",
        root / "app" / "engine" / "override_engine.py",
    ]
    for target in targets:
        tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                assert node.type is not None, f"bare except forbidden: {target}:{node.lineno}"
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
                assert name != "float", f"float() forbidden: {target}:{node.lineno}"
            if isinstance(node, ast.BinOp):
                assert not (isinstance(node.left, ast.Constant) and isinstance(node.left.value, float)), f"float arithmetic: {target}:{node.lineno}"
                assert not (isinstance(node.right, ast.Constant) and isinstance(node.right.value, float)), f"float arithmetic: {target}:{node.lineno}"

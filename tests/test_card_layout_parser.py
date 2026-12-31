"""Regression tests for Bolster/RiskBase card-per-door extraction, census tightening, and terminal HOLD watchdog."""

import asyncio
import io
from datetime import datetime, timedelta, timezone

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.engine.deterministic_parser import parse_pdf_bytes
from app.ops import intelligence as ops


def _build_bolster_card_pdf(*, extra_unparsed_door_id: str | None = None) -> bytes:
    """Build a compact synthetic Bolster/RiskBase-style card-per-door PDF with cover summary & page-split card."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    story = []

    # Cover metadata and summary table (mirrors Page 1 layout)
    story.append(Paragraph("Thameside Wharf Fire Door Inspection Report", styles["Title"]))
    story.append(Paragraph("Report Reference: BLST-TW-2026-1148", styles["Normal"]))
    story.append(Paragraph("Client / Managing Agent: Thameside Estates Ltd", styles["Normal"]))
    story.append(Paragraph("Site Name & Address: Thameside Wharf Residential — Blocks A & B, London SE1 2AA", styles["Normal"]))
    story.append(Paragraph("Survey Date: 14 December 2026", styles["Normal"]))
    story.append(Paragraph("Standard: BS 8214:2016", styles["Normal"]))
    story.append(Paragraph("TOTAL ESTATE SURVEYED 3", styles["Normal"]))
    story.append(Spacer(1, 10))

    summary_data = [
        ["ID", "Block / Floor", "Location", "Rating", "Status"],
        ["TW-A-01", "Block A — Ground", "Main Lobby to Bin Chute", "FD60S", "PASS"],
        ["TW-A-05", "Block A — 1st Floor", "Cross-Corridor Smoke Lobby", "FD30S", "FAIL"],
        ["TW-B-15", "Block B — Ground", "Staircore Entrance", "FD60", "FAIL"],
    ]
    summary_table = Table(summary_data, colWidths=[65, 115, 165, 55, 55])
    summary_table.setStyle(
        TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ])
    )
    story.append(summary_table)

    # Page 2: Card 1 (PASS) + Card 2 header (Double Leaf FAIL) starting before page break
    story.append(PageBreak())
    story.append(Paragraph("DOOR TW-A-01 | Main Lobby to Bin Chute FD60S PASS", styles["Heading3"]))
    story.append(Paragraph("Block / Floor: Block A — Ground Asset QR: QR-TW-0101 Configuration: Single Leaf", styles["Normal"]))
    story.append(Paragraph("Inspection Criterion", styles["Normal"]))
    story.append(Paragraph("Perimeter & Threshold Gaps Head: 2.5mm | Hinge: 2.5mm | Lock: 2.5mm | Threshold: 3.0mm", styles["Normal"]))
    story.append(Paragraph("SPECIFIED REMEDIAL WORKS — TW-A-01 (PASS)", styles["Normal"]))
    story.append(Paragraph("Inspector Notes: Door assembly compliant with BS 8214:2016.", styles["Normal"]))
    story.append(Spacer(1, 12))

    # Start Double Leaf card on Page 2 and split its remedials/notes onto Page 3
    story.append(Paragraph("DOOR TW-A-05 | Cross-Corridor Smoke Lobby FD30S Double Leaf / Pair FAIL", styles["Heading3"]))
    story.append(Paragraph("Block / Floor: Block A — 1st Floor Asset QR: QR-TW-0105 Configuration: Double Leaf / Pair", styles["Normal"]))
    story.append(Paragraph("Inspection Criterion", styles["Normal"]))
    crit_table = Table([
        ["Perimeter & Threshold Gaps", "Head: 3.5mm | Hinge: 3.0mm | Meeting: 4.0mm | Threshold: 3.0mm", "FAIL", "Defect", "Excess gap"],
        ["Closer & Self-Closing", "Primary leaf closer leaking oil", "FAIL", "Defect", "Replace"],
    ], colWidths=[110, 180, 45, 55, 65])
    crit_table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey)]))
    story.append(crit_table)

    # Page 3: Continuation of TW-A-05 + Card 3 (TW-B-15)
    story.append(PageBreak())
    story.append(Paragraph("SPECIFIED REMEDIAL WORKS — TW-A-05 (FAIL)", styles["Normal"]))
    story.append(Paragraph("• Replace leaking overhead closer on primary leaf with 1x EN3-5 closer.", styles["Normal"]))
    story.append(Paragraph("• Renew 15x4mm combined intumescent & brush smoke seal.", styles["Normal"]))
    story.append(Paragraph("Inspector Notes: Active leaf requires closer replacement.", styles["Normal"]))
    story.append(Paragraph("Access & Logistics: Communal cross-corridor — keep route clear.", styles["Normal"]))
    story.append(Spacer(1, 12))

    story.append(Paragraph("DOOR TW-B-15 | Staircore Entrance FD60 FAIL", styles["Heading3"]))
    story.append(Paragraph("Block / Floor: Block B — Ground Asset QR: QR-TW-0215 Configuration: Single Leaf", styles["Normal"]))
    story.append(Paragraph("Inspection Criterion", styles["Normal"]))
    story.append(Paragraph("Mandatory Fire Signage Keep Shut sign missing on stair side", styles["Normal"]))
    story.append(Paragraph("SPECIFIED REMEDIAL WORKS — TW-B-15 (FAIL)", styles["Normal"]))
    story.append(Paragraph("• Supply and fix 1x Fire Door Keep Shut circular sign (76mm dia).", styles["Normal"]))
    story.append(Paragraph("Inspector Notes: Minor signage defect.", styles["Normal"]))

    if extra_unparsed_door_id:
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"Note: Door schedule also references {extra_unparsed_door_id} pending card export.", styles["Normal"]))

    doc.build(story)
    return buf.getvalue()


def test_bolster_pipe_card_extraction_and_page_split_with_clean_census():
    pdf_bytes = _build_bolster_card_pdf()
    res = parse_pdf_bytes(pdf_bytes)

    doors = res["doors"]
    assert len(doors) == 3
    assert [d["door_id"] for d in doors] == ["TW-A-01", "TW-A-05", "TW-B-15"]

    by_id = {d["door_id"]: d for d in doors}
    assert by_id["TW-A-01"]["status"] == "pass"
    assert by_id["TW-A-01"]["rating"] == "FD60S"
    assert by_id["TW-A-01"]["leaf_count"] == 1

    # Card split across Page 2 -> Page 3 must preserve double leaf metadata & Page 3 remedials/notes
    tw_a05 = by_id["TW-A-05"]
    assert tw_a05["status"] == "fail"
    assert tw_a05["rating"] == "FD30S"
    assert tw_a05["leaf_count"] == 2
    assert tw_a05["door_type"] == "Double Leaf / Pair"
    assert "EN3-5 closer" in tw_a05["proposed_action"]
    assert "Active leaf requires closer replacement" in tw_a05["surveyor_notes"]
    assert "Communal cross-corridor" in tw_a05["surveyor_notes"]

    assert by_id["TW-B-15"]["status"] == "fail"
    assert by_id["TW-B-15"]["rating"] == "FD60"

    # Independent census must exclude Asset QR tags (QR-TW-*) and report reference prefix (BLST-TW-2026)
    census = res["census"]
    assert census["independent_total"] == 3
    assert census["unique_ids"] == ["TW-A-01", "TW-A-05", "TW-B-15"]

    # No spurious UNPARSEABLE_DOOR_ROW from interior card table on Page 2
    assert res["_review_reasons"] == []
    assert res["release_state"] == "READY"
    assert res["total_doors_declared"] == 3
    assert res["survey_standard"] == "BS 8214:2016"


def test_census_still_fail_closes_when_real_door_is_missing():
    pdf_bytes = _build_bolster_card_pdf(extra_unparsed_door_id="TW-C-99")
    res = parse_pdf_bytes(pdf_bytes)

    assert len(res["doors"]) == 3
    assert res["census"]["independent_total"] == 4
    assert "TW-C-99" in res["census"]["unique_ids"]
    assert any("HOLD_EXTRACTION_INCOMPLETE" in r for r in res["_review_reasons"])
    assert res["needs_review"] is True
    assert res["release_state"] != "READY"


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeOpsClient:
    def __init__(self, legacy_rows, survey_rows=None):
        self.legacy_rows = legacy_rows
        self.survey_rows = survey_rows or []
        self.calls = []
        self.ops_supabase_url = "https://example.supabase.co"
        self.ops_supabase_headers = {"apikey": "unit-test", "Authorization": "Bearer unit-test"}

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, params))
        if url.endswith("/compliance_jobs"):
            return _FakeResp(self.legacy_rows)
        return _FakeResp(self.survey_rows)


def test_watchdog_ignores_terminal_hold_but_catches_overdue_non_held_draft():
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    held_job = {
        "job_id": "fd_hold_terminal_001",
        "status": "completed",
        "delivery_status": "held",
        "release_state": "HOLD_TIER_B_MANUAL",
        "draft_created_at": None,
        "updated_at": old_ts,
    }
    overdue_ready_job = {
        "job_id": "fd_ready_overdue_002",
        "status": "completed",
        "delivery_status": None,
        "release_state": "READY",
        "draft_created_at": None,
        "updated_at": old_ts,
    }

    client = _FakeOpsClient(legacy_rows=[held_job, overdue_ready_job])
    stuck_rows = asyncio.run(ops._query_jobs(client, "stuck"))
    stuck_ids = {r["job_id"] for r in stuck_rows}
    assert "fd_hold_terminal_001" not in stuck_ids
    assert "fd_ready_overdue_002" in stuck_ids

    # Verify PostgREST filter explicitly excludes delivery_status=held
    legacy_call = next(params for url, params in client.calls if url.endswith("/compliance_jobs"))
    assert "delivery_status.neq.held" in legacy_call["or"]

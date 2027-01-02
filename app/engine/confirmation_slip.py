"""Always-on contractor confirmation slip and synchronized PDF/message output.

Both artifacts are rendered from one immutable canonical payload. The PDF uses
embedded Unicode TrueType fonts (including the pound sign); the text artifact
uses the same values and ordering, so the two channels cannot diverge by a
second independent calculation.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from app.engine.money import q2
from app.engine.confusion_ledger import ConfusionLedger, build_confusion_ledger, verify_confusion_ledger

LONDON = ZoneInfo("Europe/London")
EXCLUSIONS = (
    "Asbestos removal or asbestos surveys",
    "Concealed frame voids or concealed structural conditions",
    "Out-of-hours access unless expressly itemised",
    "Making-good, redecoration and finishes unless expressly itemised",
    "Third-party BM TRADA / FIRAS certification unless expressly itemised",
)
QUOTE_VALIDITY_DAYS = 30
FULL_REPLACEMENT_ACTIONS = {"FULL_REPLACE", "FULL_REPLACEMENT", "DOORSET_REPLACEMENT", "COMPLETE_DOOR_REPLACEMENT"}
NO_ACCESS_STATUSES = {"NO_ACCESS", "LOCKED", "TENANT_REFUSED", "REFUSED_ACCESS", "UNABLE_TO_ACCESS"}


@dataclass(frozen=True)
class ConfirmationSlipArtifacts:
    payload: dict[str, Any]
    pdf_bytes: bytes
    message_text: str
    slip_hash: str
    slip_code: str
    pdf_path: str | None = None
    message_path: str | None = None


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=lambda item: str(item))}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported canonical slip value: {type(value).__name__}")


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(_canonical(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _money(value: Any, field: str) -> str:
    return format(q2(value, field), ".2f")


def _count(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _text(value: Any, field: str, *, required: bool = False, limit: int = 300) -> str:
    if value is None:
        output = ""
    else:
        output = str(value).strip()
    if required and not output:
        raise ValueError(f"{field} is required")
    if len(output) > limit:
        output = output[:limit]
    return output


def _door_status(door: Mapping[str, Any]) -> str:
    return str(door.get("compliance_status") or door.get("status") or door.get("access_status") or "").strip().upper().replace("-", "_").replace(" ", "_")


def _door_action(door: Mapping[str, Any]) -> str:
    value = door.get("action_code") or door.get("remedial_action") or door.get("replacement_action") or ""
    if not value:
        actions = door.get("remedial_actions") or door.get("actions") or []
        if isinstance(actions, list) and actions:
            value = actions[0]
        elif isinstance(actions, str):
            value = actions
    return str(value).strip()


def _door_census(verified_job: Mapping[str, Any], doors: list[Mapping[str, Any]]) -> dict[str, int]:
    raw = verified_job.get("door_census")
    if isinstance(raw, Mapping):
        compliant = _count(raw.get("compliant", raw.get("pass", 0)), "door_census.compliant")
        remedial = _count(raw.get("remedial", raw.get("fail", 0)), "door_census.remedial")
        replacement = _count(raw.get("full_replacement", raw.get("replacements", 0)), "door_census.full_replacement")
        no_access = _count(raw.get("no_access", 0), "door_census.no_access")
        excluded = _count(raw.get("flagged_excluded", raw.get("excluded", 0)), "door_census.flagged_excluded")
        detected = _count(raw.get("total_doors_detected", raw.get("total", compliant + remedial + replacement + no_access + excluded)), "door_census.total_doors_detected")
    else:
        compliant = remedial = replacement = no_access = excluded = 0
        for door in doors:
            status = _door_status(door)
            action = _door_action(door).upper().replace(" ", "_")
            if status == "EXCLUDED" or door.get("excluded") is True:
                excluded += 1
            elif status in NO_ACCESS_STATUSES:
                no_access += 1
            elif action in FULL_REPLACEMENT_ACTIONS:
                replacement += 1
            elif status in {"FAIL", "NON_COMPLIANT"} or action:
                remedial += 1
            elif status in {"PASS", "COMPLIANT"}:
                compliant += 1
            else:
                excluded += 1
        detected = compliant + remedial + replacement + no_access + excluded
    arithmetic_total = compliant + remedial + replacement + no_access + excluded
    if detected != arithmetic_total:
        raise ValueError(
            "Door census conservation failed: total_doors_detected must equal "
            "compliant + remedial + full_replacement + no_access + flagged_excluded"
        )
    return {
        "total_doors_detected": detected,
        "compliant": compliant,
        "remedial": remedial,
        "full_replacement": replacement,
        "no_access": no_access,
        "flagged_excluded": excluded,
    }


def _financial_summary(verified_job: Mapping[str, Any]) -> dict[str, str]:
    source = verified_job.get("financial_summary")
    if not isinstance(source, Mapping):
        source = verified_job.get("financial_outputs")
    if not isinstance(source, Mapping):
        raise ValueError("financial_summary mapping is required")
    subtotal = _money(source.get("subtotal_gbp", source.get("job_subtotal_gbp")), "subtotal_gbp")
    prelims = _money(source.get("prelims_gbp", source.get("prelims", "0.00")), "prelims_gbp")
    vat_amount = _money(source.get("vat_amount_gbp", source.get("vat_total_gbp", source.get("vat_gbp"))), "vat_amount_gbp")
    grand = _money(source.get("grand_total_gbp", source.get("gross_total_gbp", source.get("grand_total"))), "grand_total_gbp")
    vat_mode = _text(source.get("vat_mode") or source.get("vat_treatment"), "vat_mode", required=True, limit=60).upper()
    summary = {
        "subtotal_gbp": subtotal,
        "prelims_gbp": prelims,
        "vat_mode": vat_mode,
        "vat_amount_gbp": vat_amount,
        "grand_total_gbp": grand,
    }
    if vat_mode in {"CIS_REVERSE_CHARGE_0", "REVERSE_CHARGE_0", "DRC_20", "CIS_REVERSE_CHARGE"}:
        summary["vat_note"] = (
            "HMRC Domestic Reverse Charge: VAT is accounted for by the customer where the statutory "
            "conditions apply. Confirm the correct treatment and CIS status before invoicing."
        )
    else:
        summary["vat_note"] = "VAT treatment shown is the contractor-supplied job setting; verify before formal issue."
    return summary


def _ledger_payload(ledger: ConfusionLedger | Mapping[str, Any] | None, verified_job: Mapping[str, Any]) -> dict[str, Any]:
    if ledger is None:
        ledger = build_confusion_ledger(
            holds=verified_job.get("blocking_holds", verified_job.get("holds", [])),
            advisory_warnings=verified_job.get("advisory_warnings", []),
            no_access_doors=verified_job.get("no_access_doors", []),
            excluded_doors=verified_job.get("excluded_doors", []),
            replacement_overlap_decisions=verified_job.get("replacement_overlap_decisions", []),
            pricing_assumptions=verified_job.get("pricing_assumptions", []),
        )
    payload = ledger.as_payload() if isinstance(ledger, ConfusionLedger) else dict(ledger)
    if not verify_confusion_ledger(payload):
        raise ValueError("Confusion ledger hash or schema is invalid")
    return payload


def _high_impact_rows(doors: list[Mapping[str, Any]]) -> list[dict[str, str]]:
    selected: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for index, door in enumerate(doors):
        status = _door_status(door)
        action = _door_action(door)
        action_token = action.upper().replace(" ", "_")
        key = str(door.get("door_uid") or door.get("door_id") or f"row-{index}")
        if action_token in FULL_REPLACEMENT_ACTIONS or status in NO_ACCESS_STATUSES:
            selected[key] = (index, door)
    remedial_candidates: list[tuple[Decimal, int, Mapping[str, Any]]] = []
    for index, door in enumerate(doors):
        status = _door_status(door)
        action = _door_action(door)
        if status not in {"FAIL", "NON_COMPLIANT"} or not action:
            continue
        if action.upper().replace(" ", "_") in FULL_REPLACEMENT_ACTIONS:
            continue
        amount_raw = door.get("line_total_gbp", door.get("billable_total_gbp", door.get("total_gbp", "0.00")))
        amount = q2(amount_raw, "high_impact.line_total_gbp")
        remedial_candidates.append((amount, index, door))
    for _, index, door in sorted(remedial_candidates, key=lambda item: (-item[0], item[1]))[:5]:
        selected[str(door.get("door_uid") or door.get("door_id") or f"row-{index}")] = (index, door)
    output: list[dict[str, str]] = []
    for _, door in sorted(selected.values(), key=lambda item: item[0]):
        output.append({
            "door_id": _text(door.get("door_id") or door.get("door_uid"), "door_id", limit=80) or "Not recorded",
            "location": _text(door.get("location") or door.get("floor_or_location") or door.get("floor"), "location", limit=120) or "Not supplied",
            "fire_rating": _text(door.get("fire_rating") or door.get("rating"), "fire_rating", limit=40) or "Not stated",
            "action": _door_action(door) or _door_status(door) or "Review required",
            "line_total_gbp": _money(door.get("line_total_gbp", door.get("billable_total_gbp", door.get("total_gbp", "0.00"))), "high_impact.line_total_gbp"),
        })
    return output


def build_confirmation_slip_payload(
    verified_job: Mapping[str, Any],
    ledger: ConfusionLedger | Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the sole canonical object consumed by both slip renderers."""
    if not isinstance(verified_job, Mapping):
        raise TypeError("verified_job must be a mapping")
    doors_value = verified_job.get("doors") or verified_job.get("output_doors") or []
    if not isinstance(doors_value, list) or any(not isinstance(item, Mapping) for item in doors_value):
        raise ValueError("doors must be a list of mappings")
    doors = list(doors_value)
    job_ref = _text(verified_job.get("job_ref") or verified_job.get("job_id"), "job_ref", required=True, limit=100)
    contractor = _text(verified_job.get("contractor_name"), "contractor_name", required=True, limit=160)
    survey_file = _text(verified_job.get("survey_file_name") or verified_job.get("source_file"), "survey_file_name", required=True, limit=180)
    survey_sha = str(verified_job.get("survey_sha256") or "").strip().lower()
    survey_bytes = verified_job.get("survey_bytes")
    if survey_bytes is not None:
        if not isinstance(survey_bytes, (bytes, bytearray)):
            raise TypeError("survey_bytes must be bytes")
        survey_sha = hashlib.sha256(bytes(survey_bytes)).hexdigest()
    if len(survey_sha) != 64 or any(ch not in "0123456789abcdef" for ch in survey_sha):
        raise ValueError("survey_sha256 must be a 64-character SHA-256 hex digest or survey_bytes must be supplied")
    revision = verified_job.get("revision_number", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("revision_number must be a non-negative integer")
    card = verified_job.get("rate_card")
    card_version = verified_job.get("rate_card_version")
    if not card_version and isinstance(card, Mapping):
        card_version = card.get("version")
    card_version = _text(card_version, "rate_card_version", limit=80) or "UNVERSIONED_LEGACY"
    instant = now or datetime.now(tz=LONDON)
    if instant.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    uk_date = instant.astimezone(LONDON).strftime("%d/%m/%Y")
    census = _door_census(verified_job, doors)
    financial = _financial_summary(verified_job)
    ledger_payload = _ledger_payload(ledger, verified_job)
    high_impact = _high_impact_rows(doors)
    scope = {
        "survey_date_scope": _text(verified_job.get("survey_date") or "Scope is limited to the survey evidence supplied for this job.", "survey_date_scope", limit=240),
        "access_assumptions": "Standard working-hours access to the listed areas, with doors and relevant rooms made available by the contractor/client.",
        "exclusions": list(EXCLUSIONS),
        "quote_validity_days": QUOTE_VALIDITY_DAYS,
    }
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "job_ref": job_ref,
        "contractor_name": contractor,
        "survey_file_name": survey_file,
        "survey_sha256_12": survey_sha[:12].upper(),
        "revision_number": revision,
        "uk_date": uk_date,
        "rate_card_version": card_version,
        "door_census": census,
        "financial_summary": financial,
        "scope_and_exclusions": scope,
        "high_impact_check": high_impact,
        "open_questions": [dict(item) for item in ledger_payload["entries"]],
        "ledger_hash": ledger_payload["ledger_hash"],
        "zero_discrepancy_signoff": (
            f"Automated verification found 0 discrepancies across all {census['total_doors_detected']} doors. "
            "Before we release the final formal quote pack, please verify the door counts, major replacements, "
            "and totals above and reply CONFIRMED [SLIP_CODE] (or list any adjustments required)."
            if not ledger_payload["entries"] else ""
        ),
    }
    canonical_payload = _canonical_bytes(payload)
    slip_hash = hashlib.sha256(canonical_payload).hexdigest()
    slip_code_hash = hashlib.sha256(canonical_payload + slip_hash.encode("ascii")).hexdigest()[:12].upper()
    payload["slip_hash"] = slip_hash
    payload["slip_code"] = f"FD-{slip_code_hash}"
    return payload


def _message_from_payload(payload: Mapping[str, Any]) -> str:
    census = payload["door_census"]
    fin = payload["financial_summary"]
    scope = payload["scope_and_exclusions"]
    lines = [
        "CONTRACTOR CONFIRMATION SLIP — PRE-SEND REVIEW",
        f"Job Ref: {payload['job_ref']}",
        f"Contractor Name: {payload['contractor_name']}",
        f"Survey File Name: {payload['survey_file_name']}",
        f"Survey SHA-256 (12-char): {payload['survey_sha256_12']}",
        f"Revision #: {payload['revision_number']}",
        f"UK Date (DD/MM/YYYY, Europe/London): {payload['uk_date']}",
        f"Rate Card Version: {payload['rate_card_version']}",
        f"Slip Verification Code: {payload['slip_code']}",
        f"Full Slip SHA-256: {payload['slip_hash']}",
        "",
        "DOOR CENSUS BREAKDOWN",
        f"Total Doors Detected = {census['total_doors_detected']} = Compliant {census['compliant']} + Remedial {census['remedial']} + Full Replacement {census['full_replacement']} + No Access {census['no_access']} + Flagged/Excluded {census['flagged_excluded']}",
        f"No Access: {census['no_access']}",
        f"Flagged / Excluded: {census['flagged_excluded']}",
        "",
        "FINANCIAL SUMMARY",
        f"Subtotal (£): £{fin['subtotal_gbp']}",
        f"Prelims (£): £{fin['prelims_gbp']}",
        f"VAT Mode: {fin['vat_mode']}",
        f"VAT Amount (£): £{fin['vat_amount_gbp']}",
        f"Grand Total (£): £{fin['grand_total_gbp']}",
        fin["vat_note"],
        "",
        "STANDARD UK COMMERCIAL SCOPE & EXCLUSIONS",
        f"Survey-date scope: {scope['survey_date_scope']}",
        f"Access assumptions: {scope['access_assumptions']}",
        *[f"Exclusion: {item}" for item in scope["exclusions"]],
        f"Quote validity: {scope['quote_validity_days']} days.",
        "",
        "30-SECOND HIGH-IMPACT CHECK",
        "Door ID | Location | Fire Rating | Action | Line Total (£)",
    ]
    if payload["high_impact_check"]:
        lines.extend(
            f"{row['door_id']} | {row['location']} | {row['fire_rating']} | {row['action']} | £{row['line_total_gbp']}"
            for row in payload["high_impact_check"]
        )
    else:
        lines.append("No full replacements, no-access doors or priced remedial top-five entries.")
    lines.extend(["", "OPEN QUESTIONS / SIGN-OFF"])
    if payload["open_questions"]:
        for index, query in enumerate(payload["open_questions"], start=1):
            ref = " ".join(part for part in (query["source_file"], query["source_page_or_row"]) if part)
            lines.append(
                f"{index}. [{query['severity']}] {query['category']} — Door {query['door_id'] or 'Not specified'} — {ref}"
            )
            lines.append(f"   Evidence: {query['raw_source_text'] or 'No source snippet recorded'}")
            lines.append(f"   Engine doubt: {query['engine_doubt_reason']}")
            lines.append(f"   Please confirm: {query['suggested_contractor_question']}")
    else:
        lines.append(
            f"Automated verification found 0 discrepancies across all {census['total_doors_detected']} doors. "
            "Before we release the final formal quote pack, please verify the door counts, major replacements, "
            f"and totals above and reply CONFIRMED {payload['slip_code']} (or list any adjustments required)."
        )
    lines.extend(["", f"Reply exactly: CONFIRMED {payload['slip_code']} — or list the adjustments required."])
    return "\n".join(lines) + "\n"


def _font_names() -> tuple[str, str]:
    from reportlab import __file__ as reportlab_file
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    regular_name, bold_name = "FDESTUnicode", "FDESTUnicode-Bold"
    registered = set(pdfmetrics.getRegisteredFontNames())
    if regular_name in registered and bold_name in registered:
        return regular_name, bold_name
    root = Path(reportlab_file).parent
    candidates = [
        (root / "fonts" / "Vera.ttf", root / "fonts" / "VeraBd.ttf"),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
    ]
    for regular, bold in candidates:
        if regular.is_file() and bold.is_file():
            pdfmetrics.registerFont(TTFont(regular_name, str(regular)))
            pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
            return regular_name, bold_name
    raise RuntimeError("No Unicode TrueType font available; refusing to emit a PDF with a missing pound-sign glyph")


def _render_pdf(payload: Mapping[str, Any]) -> bytes:
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    regular_font, bold_font = _font_names()
    buffer = BytesIO()
    try:
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            "FDESTTitle", parent=styles["Title"], fontName=bold_font, fontSize=15,
            leading=18, textColor=colors.HexColor("#17365D"), alignment=TA_LEFT, spaceAfter=4,
        )
        section_style = ParagraphStyle(
            "FDESTSection", parent=styles["Heading2"], fontName=bold_font,
            fontSize=9.2, leading=11, textColor=colors.HexColor("#17365D"),
            spaceBefore=5, spaceAfter=3,
        )
        body_style = ParagraphStyle(
            "FDESTBody", parent=styles["BodyText"], fontName=regular_font,
            fontSize=7.6, leading=9.2, spaceAfter=1,
        )
        small_style = ParagraphStyle("FDESTSmall", parent=body_style, fontSize=6.8, leading=8.0)
        header_style = ParagraphStyle(
            "FDESTHeader", parent=body_style, fontName=bold_font,
            textColor=colors.white, fontSize=7.2, leading=8.2,
        )

        def para(value: Any, style=body_style) -> Any:
            return Paragraph(html.escape(str(value)).replace("\n", "<br/>"), style)

        doc = SimpleDocTemplate(
            buffer, pagesize=A4, rightMargin=13 * mm, leftMargin=13 * mm,
            topMargin=12 * mm, bottomMargin=14 * mm,
            title=f"Confirmation Slip — {payload['job_ref']}",
            author="FDEST",
            subject=f"Slip verification {payload['slip_code']}",
        )
        story: list[Any] = [
            para("CONTRACTOR CONFIRMATION SLIP — PRE-SEND REVIEW", title_style),
            para(
                f"Job Ref: {payload['job_ref']}  |  Contractor: {payload['contractor_name']}  |  "
                f"Revision: {payload['revision_number']}  |  UK Date: {payload['uk_date']}",
                body_style,
            ),
            para(
                f"Survey: {payload['survey_file_name']}  |  SHA-256: {payload['survey_sha256_12']}  |  "
                f"Rate Card: {payload['rate_card_version']}",
                small_style,
            ),
            para(f"Slip Verification Code: {payload['slip_code']}  |  Full Slip SHA-256: {payload['slip_hash']}", small_style),
            para("Door Census Breakdown", section_style),
        ]
        census = payload["door_census"]
        census_rows = [[para("Total Detected", header_style), para("Compliant", header_style), para("Remedial", header_style), para("Full Replacement", header_style), para("No Access", header_style), para("Flagged / Excluded", header_style)]]
        census_rows.append([para(census["total_doors_detected"]), para(census["compliant"]), para(census["remedial"]), para(census["full_replacement"]), para(census["no_access"]), para(census["flagged_excluded"])])
        census_table = Table(census_rows, colWidths=[30*mm, 24*mm, 22*mm, 30*mm, 22*mm, 34*mm], repeatRows=1)
        census_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#AAB7C4")),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([census_table, para("Explicit counts: No Access = " + str(census["no_access"]) + "; Flagged / Excluded = " + str(census["flagged_excluded"]), small_style), para("Financial Summary", section_style)])
        fin = payload["financial_summary"]
        financial_rows = [
            [para("Subtotal (£)", header_style), para("Prelims (£)", header_style), para("VAT Mode", header_style), para("VAT Amount (£)", header_style), para("Grand Total (£)", header_style)],
            [para(fin["subtotal_gbp"]), para(fin["prelims_gbp"]), para(fin["vat_mode"]), para(fin["vat_amount_gbp"]), para(fin["grand_total_gbp"])],
        ]
        financial_table = Table(financial_rows, colWidths=[29*mm, 24*mm, 42*mm, 31*mm, 34*mm], repeatRows=1)
        financial_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#AAB7C4")),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([financial_table, para(fin["vat_note"], small_style), para("Standard UK Commercial Scope & Exclusions", section_style)])
        scope = payload["scope_and_exclusions"]
        story.append(para("Survey-date scope: " + scope["survey_date_scope"], body_style))
        story.append(para("Access assumptions: " + scope["access_assumptions"], body_style))
        for item in scope["exclusions"]:
            story.append(para("• " + item, small_style))
        story.extend([para(f"Quote validity: {scope['quote_validity_days']} days.", small_style), para("30-Second High-Impact Check", section_style)])
        high_rows = [[para("Door ID", header_style), para("Location", header_style), para("Fire Rating", header_style), para("Action", header_style), para("Line Total (£)", header_style)]]
        for item in payload["high_impact_check"]:
            high_rows.append([para(item["door_id"]), para(item["location"]), para(item["fire_rating"]), para(item["action"]), para(item["line_total_gbp"])])
        if len(high_rows) == 1:
            high_rows.append([para("—"), para("No high-impact exceptions identified", small_style), para("—"), para("—"), para("0.00")])
        high_table = Table(high_rows, colWidths=[24*mm, 39*mm, 22*mm, 60*mm, 27*mm], repeatRows=1)
        high_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#AAB7C4")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        story.extend([high_table, para("Open Questions / Sign-Off", section_style)])
        queries = payload["open_questions"]
        if queries:
            q_rows = [[para("#", header_style), para("Severity / Category", header_style), para("Door / Page or Row", header_style), para("Evidence / Question", header_style)]]
            for index, query in enumerate(queries, start=1):
                page = " ".join(part for part in (query["source_file"], query["source_page_or_row"]) if part)
                text = (
                    f"Evidence: {query['raw_source_text']}<br/>"
                    f"Engine doubt: {query['engine_doubt_reason']}<br/>"
                    f"Contractor question: {query['suggested_contractor_question']}"
                )
                q_rows.append([
                    para(index),
                    para(query["severity"] + " / " + query["category"]),
                    para((query["door_id"] or "—") + " / " + page),
                    Paragraph("<br/>".join(html.escape(part) for part in text.split("<br/>")), small_style),
                ])
            query_table = Table(q_rows, colWidths=[8*mm, 38*mm, 37*mm, 89*mm], repeatRows=1)
            query_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#7F6000")),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#C9B77C")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(query_table)
        else:
            story.append(para(payload["zero_discrepancy_signoff"], body_style))
        story.extend([
            Spacer(1, 4),
            para("Reply: CONFIRMED " + payload["slip_code"] + " — or list any adjustments required.", body_style),
        ])

        def footer(canvas: Any, page_doc: Any) -> None:
            canvas.saveState()
            canvas.setFont(regular_font, 6.5)
            canvas.setFillColor(colors.HexColor("#64748B"))
            canvas.drawString(13 * mm, 8 * mm, f"FDEST • {payload['job_ref']} • {payload['slip_code']}")
            canvas.drawRightString(A4[0] - 13 * mm, 8 * mm, f"Page {page_doc.page}")
            canvas.restoreState()

        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        return buffer.getvalue()
    finally:
        buffer.close()


def render_confirmation_slip(
    verified_job: Mapping[str, Any],
    ledger: ConfusionLedger | Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> ConfirmationSlipArtifacts:
    """Render PDF and message from one verified canonical payload, without I/O."""
    payload = build_confirmation_slip_payload(verified_job, ledger, now=now)
    pdf_bytes = _render_pdf(payload)
    message_text = _message_from_payload(payload)
    return ConfirmationSlipArtifacts(
        payload=payload,
        pdf_bytes=pdf_bytes,
        message_text=message_text,
        slip_hash=payload["slip_hash"],
        slip_code=payload["slip_code"],
    )


def generate_confirmation_slip(
    verified_job: Mapping[str, Any],
    output_dir: str | os.PathLike[str],
    ledger: ConfusionLedger | Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> ConfirmationSlipArtifacts:
    """Write the paired artifacts with temporary-file staging and cleanup."""
    rendered = render_confirmation_slip(verified_job, ledger, now=now)
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    pdf_target = directory / "confirmation_slip.pdf"
    message_target = directory / "confirmation_message.txt"
    temporary_paths: list[Path] = []
    try:
        for target, data in (
            (pdf_target, rendered.pdf_bytes),
            (message_target, rendered.message_text.encode("utf-8")),
        ):
            handle = tempfile.NamedTemporaryFile(mode="wb", dir=directory, prefix=f".{target.name}.", suffix=".tmp", delete=False)
            temp_path = Path(handle.name)
            temporary_paths.append(temp_path)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                handle.close()
        os.replace(temporary_paths[0], pdf_target)
        temporary_paths.pop(0)
        os.replace(temporary_paths[0], message_target)
        temporary_paths.pop(0)
        return ConfirmationSlipArtifacts(
            payload=rendered.payload,
            pdf_bytes=rendered.pdf_bytes,
            message_text=rendered.message_text,
            slip_hash=rendered.slip_hash,
            slip_code=rendered.slip_code,
            pdf_path=str(pdf_target),
            message_path=str(message_target),
        )
    finally:
        for temp_path in temporary_paths:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

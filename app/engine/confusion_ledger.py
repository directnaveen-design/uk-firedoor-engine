"""Deterministic, PII-scrubbed contractor confusion ledger (Batch 8).

The ledger deliberately records uncertainty rather than guessing. Every record
uses a fail-closed stance, stable content-derived identifiers and a canonical
SHA-256 digest suitable for binding to a confirmation slip.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from app.security.pii_scrubber import scrub_text

MAX_RAW_SOURCE_CHARS = 500
BLOCKING_HOLD = "BLOCKING_HOLD"
ADVISORY_CONFIRM = "ADVISORY_CONFIRM"
FAIL_CLOSED_STANCE = "DO_NOT_PRICE_OR_RELEASE_UNTIL_CONTRACTOR_CONFIRMS"

ENTRY_FIELDS = (
    "query_id",
    "severity",
    "category",
    "door_id",
    "location",
    "source_file",
    "source_page_or_row",
    "raw_source_text",
    "engine_doubt_reason",
    "default_engine_stance",
    "suggested_contractor_question",
)


@dataclass(frozen=True)
class ConfusionLedger:
    """Immutable ordered ledger and digest of its canonical entry set."""

    entries: tuple[dict[str, str], ...]
    ledger_hash: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "entries": [dict(entry) for entry in self.entries],
            "ledger_hash": self.ledger_hash,
        }


def _text(value: Any, limit: int = 500) -> str:
    if value is None:
        return ""
    return scrub_text(str(value)).strip()[:limit]


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _question(category: str, door_id: str, reason: str) -> str:
    subject = f"door {door_id}" if door_id else "the item below"
    if category == "NO_ACCESS":
        return f"Please confirm the access status and agree a re-attendance visit for {subject}."
    if category == "EXCLUDED_DOOR":
        return f"Please confirm that {subject} is intentionally excluded from the priced scope."
    if category == "REPLACEMENT_OVERLAP":
        return f"Please confirm whether {subject} requires full replacement or only the listed remedial works; do not price both."
    if category == "PRICING_ASSUMPTION":
        return f"Please confirm the pricing assumption for {subject}: {reason or 'the stated rate or quantity'}."
    if category == "ADVISORY_WARNING":
        return f"Please review and confirm the advisory for {subject}: {reason or 'the item noted'}."
    return f"Please clarify and confirm {subject}: {reason or 'the unresolved survey evidence'}."


def _normalise_record(
    record: Mapping[str, Any],
    *,
    severity: str,
    category: str,
    fallback_reason: str = "",
) -> dict[str, str]:
    door_id = _text(record.get("door_id") or record.get("door_uid") or record.get("door_ref"), 100)
    location = _text(record.get("location") or record.get("floor_or_location") or record.get("floor") or record.get("building_or_block"), 180)
    source_file = _text(record.get("source_file") or record.get("survey_file_name") or record.get("file_name"), 180)
    page_ref = _text(record.get("source_page_or_row") or record.get("page_or_row_ref") or record.get("source_page") or record.get("page") or record.get("row_ref"), 100)
    raw = _text(
        record.get("raw_source_text")
        or record.get("raw_source_snippet")
        or record.get("source_snippet")
        or record.get("evidence")
        or record.get("description")
        or record.get("message"),
        MAX_RAW_SOURCE_CHARS,
    )
    reason = _text(
        record.get("engine_doubt_reason")
        or record.get("reason")
        or record.get("hold_reason")
        or record.get("warning")
        or fallback_reason,
        400,
    )
    explicit_question = _text(record.get("suggested_contractor_question") or record.get("contractor_question"), 400)
    entry = {
        "severity": severity,
        "category": category,
        "door_id": door_id,
        "location": location,
        "source_file": source_file,
        "source_page_or_row": page_ref,
        "raw_source_text": raw,
        "engine_doubt_reason": reason or "The evidence or commercial interpretation requires contractor confirmation.",
        "default_engine_stance": FAIL_CLOSED_STANCE,
        "suggested_contractor_question": explicit_question or _question(category, door_id, reason),
    }
    stable_id = hashlib.sha256(_canonical(entry)).hexdigest()[:20].upper()
    return {"query_id": f"Q-{stable_id}", **entry}


def _iter_records(value: Any, field_name: str) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, (str, bytes)):
        return [{"message": value.decode("utf-8", "replace") if isinstance(value, bytes) else value}]
    if not isinstance(value, Iterable):
        raise TypeError(f"{field_name} must be a mapping or iterable of mappings")
    records = list(value)
    output: list[Mapping[str, Any]] = []
    for index, item in enumerate(records):
        if isinstance(item, Mapping):
            output.append(item)
        elif isinstance(item, str):
            output.append({"message": item})
        else:
            raise TypeError(f"{field_name}[{index}] must be a mapping or string")
    return output


def build_confusion_ledger(
    *,
    holds: Any = (),
    advisory_warnings: Any = (),
    no_access_doors: Any = (),
    excluded_doors: Any = (),
    replacement_overlap_decisions: Any = (),
    pricing_assumptions: Any = (),
) -> ConfusionLedger:
    """Aggregate all known uncertainty classes into a canonical ledger.

    Inputs may be mappings or iterables. The function is intentionally explicit
    about each source category so callers cannot silently collapse access,
    exclusion, replacement overlap or commercial assumptions into generic notes.
    """
    groups = (
        (holds, BLOCKING_HOLD, "HARD_HOLD", "holds"),
        (advisory_warnings, ADVISORY_CONFIRM, "ADVISORY_WARNING", "advisory_warnings"),
        (no_access_doors, BLOCKING_HOLD, "NO_ACCESS", "no_access_doors"),
        (excluded_doors, ADVISORY_CONFIRM, "EXCLUDED_DOOR", "excluded_doors"),
        (replacement_overlap_decisions, BLOCKING_HOLD, "REPLACEMENT_OVERLAP", "replacement_overlap_decisions"),
        (pricing_assumptions, ADVISORY_CONFIRM, "PRICING_ASSUMPTION", "pricing_assumptions"),
    )
    unique: dict[str, dict[str, str]] = {}
    for records, severity, category, label in groups:
        for record in _iter_records(records, label):
            entry = _normalise_record(
                record,
                severity=severity,
                category=category,
                fallback_reason=f"{label.replace('_', ' ').capitalize()} require explicit contractor confirmation.",
            )
            unique[entry["query_id"]] = entry
    entries = tuple(sorted(unique.values(), key=lambda item: (item["severity"], item["category"], item["door_id"], item["source_file"], item["source_page_or_row"], item["query_id"])))
    if any(tuple(entry.keys()) != ("query_id", *ENTRY_FIELDS[1:]) for entry in entries):
        raise ValueError("Confusion ledger entry does not match the strict schema")
    ledger_hash = hashlib.sha256(_canonical([dict(entry) for entry in entries])).hexdigest()
    return ConfusionLedger(entries=entries, ledger_hash=ledger_hash)


def verify_confusion_ledger(ledger: ConfusionLedger | Mapping[str, Any]) -> bool:
    """Recompute the digest and validate every fail-closed schema field."""
    if isinstance(ledger, ConfusionLedger):
        payload = ledger.as_payload()
    elif isinstance(ledger, Mapping):
        payload = dict(ledger)
    else:
        return False
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping) or set(entry) != set(ENTRY_FIELDS):
            return False
        if entry.get("severity") not in {BLOCKING_HOLD, ADVISORY_CONFIRM}:
            return False
        if entry.get("default_engine_stance") != FAIL_CLOSED_STANCE:
            return False
        if not all(isinstance(entry.get(field), str) for field in ENTRY_FIELDS):
            return False
    expected = hashlib.sha256(_canonical(entries)).hexdigest()
    return isinstance(payload.get("ledger_hash"), str) and payload["ledger_hash"] == expected

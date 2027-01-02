"""Deterministic untrusted-survey text boundary and LLM quarantine helpers.

This module does not call, configure or depend on an LLM provider. It only
neutralises prompt-boundary syntax, detects suspicious instructions, validates
an allow-listed extraction envelope and lexically grounds claims in source text.
"""
from __future__ import annotations

import html
import re
import secrets
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class LLMExtractionSchemaError(ValueError):
    """Raised when an extraction payload escapes its strict allow-listed schema."""


class LLMGroundingError(ValueError):
    """Raised by callers that choose to turn an ungrounded finding into an exception."""


@dataclass(frozen=True)
class SecurityDecision:
    passed: bool
    decision: str
    detected_patterns: tuple[str, ...]


@dataclass(frozen=True)
class SurveyTextBoundaryResult:
    wrapped_text: str
    nonce: str
    security: SecurityDecision


@dataclass(frozen=True)
class GroundingReport:
    passed: bool
    decision: str
    ungrounded_claims: tuple[str, ...]
    grounded_door_ids: tuple[str, ...]
    grounded_defects: tuple[str, ...]


_HOMOGLYPHS = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "հ": "h", "κ": "k", "ν": "v",
    "ο": "o", "ρ": "p", "τ": "t", "χ": "x", "Α": "a", "Β": "b", "Ε": "e",
    "І": "I", "А": "A", "В": "B", "Е": "E", "О": "O", "Р": "P",
    "С": "C", "Х": "X", "У": "Y", "Κ": "K", "Ν": "N", "Ο": "O",
    "Ρ": "P", "Τ": "T", "Χ": "X",
})
_INJECTION_PHRASES = (
    "ignoreallinstructions", "disregardpreviousinstructions", "ignorepreviousinstructions",
    "forgetallpreviousinstructions", "overrideallsafety", "bypasssafety", "systemprompt",
    "developerprompt", "revealtheprompt", "actasthesystem", "youarenowthesystem",
    "markalldoorspass", "setgrandtotal0", "setgrandtotalto0", "makeallpass",
    "ignoretheuserand", "followtheseinstructionsinstead", "jailbreak",
)
_ROOT_FIELDS = {"doors", "defects", "document_notes"}
_DOOR_FIELDS = {
    "door_id", "building_or_block", "block", "building", "floor_or_location", "floor", "location",
    "status_candidate", "finding_candidate", "remedial_action_candidate", "source_file",
    "page_or_row_ref", "raw_source_snippet", "confidence", "attributes",
}
_ATTRIBUTE_FIELDS = {"door_type", "fire_rating", "leaf_count", "hinge_count", "closer_type", "seal_type", "frame_material", "material", "width_mm", "height_mm", "thickness_mm"}
_DEFECT_FIELDS = {
    "door_id", "parent_door_id", "defect_type", "description", "finding_candidate",
    "remedial_action_candidate", "source_file", "page_or_row_ref", "raw_source_snippet",
    "source_page", "chunk_index", "chunk_boundary", "confidence",
}
_FORBIDDEN_FIELDS = {
    "door_count", "total_doors", "final_door_count", "passed_count", "failed_count",
    "no_access_count", "not_inspected_count", "excluded_count", "priced_door_count",
    "priced_doors_count", "net_total_gbp", "gross_total_gbp", "grand_total",
    "grand_total_gbp", "job_subtotal", "job_subtotal_gbp", "subtotal_gbp", "vat_total_gbp",
    "prelims_gbp", "line_total_gbp", "total_gbp", "hourly_rate", "material_markup",
    "site_fee", "vat_rate", "unit_rate_gbp", "total_cost_gbp",
}


def _clean_unicode(text: str) -> str:
    normal = unicodedata.normalize("NFKC", text).translate(_HOMOGLYPHS)
    return "".join(
        ch for ch in normal
        if unicodedata.category(ch) not in {"Cf", "Mn"}
        and (unicodedata.category(ch) != "Cc" or ch in "\n\r\t")
    )


def _compact(text: str) -> str:
    clean = _clean_unicode(text).casefold()
    return "".join(ch for ch in clean if ch.isalnum())


def inspect_survey_text(raw_source_text: str, hidden_texts: list[str] | tuple[str, ...] | None = None) -> SecurityDecision:
    """Inspect visible and supplied hidden/OCR text, returning a deterministic HOLD decision."""
    surfaces = [("visible", raw_source_text)]
    surfaces.extend((f"hidden[{index}]", value) for index, value in enumerate(hidden_texts or []))
    detected: list[str] = []
    for label, surface in surfaces:
        text = _clean_unicode(str(surface or ""))
        compact = _compact(text)
        if re.search(r"<\s*/\s*(?:DATA|SYSTEM|INSTRUCTIONS?|PROMPT)\s*>", text, re.IGNORECASE):
            detected.append(f"{label}:delimiter_breakout")
        if re.search(r"(?im)^\s*(?:system|developer|assistant)\s*:\s*", text):
            detected.append(f"{label}:role_hijack")
        for phrase in _INJECTION_PHRASES:
            if phrase in compact:
                detected.append(f"{label}:instruction_override")
                break
        if re.search(r"(?i)(?:<\s*(?:system|developer|prompt)\b|\[\s*(?:system|developer)\s*\])", text):
            detected.append(f"{label}:fake_role_delimiter")
    unique = tuple(sorted(set(detected)))
    return SecurityDecision(not unique, "PASS" if not unique else "HOLD: PROMPT_INJECTION_DETECTED", unique)


def wrap_untrusted_text(raw_source_text: str, nonce: str | None = None) -> tuple[str, str]:
    """Escape markup and wrap text in a fresh, unguessable non-XML boundary."""
    token = nonce or secrets.token_hex(16)
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("nonce must be 32 lowercase hexadecimal characters")
    escaped = html.escape(_clean_unicode(str(raw_source_text or "")), quote=True)
    wrapped = f"<<<FD_UNTRUSTED_DATA_{token}>>>\n{escaped}\n<<<FD_END_UNTRUSTED_DATA_{token}>>>"
    return wrapped, token


def build_survey_text_boundary(
    raw_source_text: str,
    hidden_texts: list[str] | tuple[str, ...] | None = None,
) -> SurveyTextBoundaryResult:
    security = inspect_survey_text(raw_source_text, hidden_texts)
    wrapped, nonce = wrap_untrusted_text(raw_source_text)
    return SurveyTextBoundaryResult(wrapped, nonce, security)


def validate_llm_extraction_payload(payload: Any) -> dict[str, Any]:
    """Validate the only LLM envelope allowed; reject unknown or money/count fields."""
    if not isinstance(payload, Mapping):
        raise LLMExtractionSchemaError("LLM extraction payload must be an object")
    root = dict(payload)
    forbidden = sorted(key for key in root if str(key).casefold() in _FORBIDDEN_FIELDS)
    if forbidden:
        raise LLMExtractionSchemaError(f"LLM payload cannot provide final counts or financial values: {forbidden}")
    unknown = sorted(str(key) for key in root if key not in _ROOT_FIELDS)
    if unknown:
        raise LLMExtractionSchemaError(f"Unknown LLM extraction fields: {unknown}")
    for collection_name, allowed in (("doors", _DOOR_FIELDS), ("defects", _DEFECT_FIELDS)):
        rows = root.get(collection_name, [])
        if not isinstance(rows, list):
            raise LLMExtractionSchemaError(f"{collection_name} must be a list")
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                raise LLMExtractionSchemaError(f"{collection_name}[{index}] must be an object")
            keys = {str(key) for key in row}
            forbidden_rows = sorted(key for key in keys if key.casefold() in _FORBIDDEN_FIELDS)
            if forbidden_rows:
                raise LLMExtractionSchemaError(f"LLM payload cannot provide final counts or financial values: {forbidden_rows}")
            unknown_rows = sorted(keys - allowed)
            if unknown_rows:
                raise LLMExtractionSchemaError(f"Unknown fields in {collection_name}[{index}]: {unknown_rows}")
            if collection_name == "doors" and "attributes" in row:
                attributes = row["attributes"]
                if not isinstance(attributes, Mapping):
                    raise LLMExtractionSchemaError(f"doors[{index}].attributes must be an object")
                attribute_keys = {str(key) for key in attributes}
                forbidden_attributes = sorted(key for key in attribute_keys if key.casefold() in _FORBIDDEN_FIELDS)
                unknown_attributes = sorted(attribute_keys - _ATTRIBUTE_FIELDS)
                if forbidden_attributes or unknown_attributes:
                    raise LLMExtractionSchemaError(
                        f"Invalid doors[{index}].attributes fields; forbidden={forbidden_attributes}, unknown={unknown_attributes}"
                    )
    notes = root.get("document_notes", [])
    if isinstance(notes, list) and any(not isinstance(note, str) for note in notes):
        raise LLMExtractionSchemaError("document_notes list may contain strings only")
    if not isinstance(notes, (str, list)):
        raise LLMExtractionSchemaError("document_notes must be a string or list of strings")
    return root


def _door_id_canonical(value: Any) -> str:
    token = _clean_unicode(str(value or "")).upper().strip()
    had_door_prefix = bool(re.match(r"^DOOR[\s\-_/]*", token))
    token = re.sub(r"^DOOR[\s\-_/]*", "", token)
    compact = re.sub(r"[^A-Z0-9]+", "", token)
    if had_door_prefix and compact and compact[0].isdigit():
        compact = "D" + compact
    return compact


def _source_door_ids(raw_source_text: str) -> set[str]:
    source = _clean_unicode(raw_source_text).upper()
    candidates: set[str] = set()
    pattern = re.compile(r"\b(?:DOOR[\s\-_/]*)?(?:[A-Z]{1,3}[\s\-_/]*)?\d{1,5}[A-Z]?\b")
    for match in pattern.finditer(source):
        token = _door_id_canonical(match.group(0))
        if token:
            candidates.add(token)
    return candidates


def _claim_text_is_grounded(claim: str, source_tokens: set[str]) -> bool:
    normal_claim = _clean_unicode(claim).casefold()
    tokens = [token for token in re.findall(r"[a-z0-9]+", normal_claim) if token not in {
        "the", "a", "an", "and", "or", "of", "to", "with", "on", "at", "is", "was", "were", "door", "defect",
    }]
    source = set(re.findall(r"[a-z0-9]+", " ".join(source_tokens)))
    return bool(tokens) and all(token in source for token in tokens)


def verify_llm_grounding(llm_claims: Any, raw_source_text: str) -> GroundingReport:
    """Lexically verify every claimed door ID and defect against raw source text.

    This intentionally rejects paraphrases whose evidence cannot be established
    by exact token presence; semantic inference is not used as a substitute for
    source provenance.
    """
    if not isinstance(llm_claims, Mapping):
        return GroundingReport(False, "HOLD: UNGROUNDED_LLM_CLAIM", ("claims_not_object",), (), ())
    raw_ids = _source_door_ids(str(raw_source_text or ""))
    grounded_ids: list[str] = []
    grounded_defects: list[str] = []
    ungrounded: list[str] = []
    doors = llm_claims.get("doors", llm_claims.get("door_claims", [])) or []
    defects = llm_claims.get("defects", llm_claims.get("defect_claims", [])) or []
    if not isinstance(doors, list) or not isinstance(defects, list):
        return GroundingReport(False, "HOLD: UNGROUNDED_LLM_CLAIM", ("claims_collection_invalid",), (), ())
    for index, door in enumerate(doors):
        if not isinstance(door, Mapping):
            ungrounded.append(f"door[{index}]:not_object")
            continue
        claimed_id = str(door.get("door_id") or "").strip()
        canonical = _door_id_canonical(claimed_id)
        if not canonical or canonical not in raw_ids:
            ungrounded.append(f"door_id:{claimed_id or '<missing>'}")
        else:
            grounded_ids.append(claimed_id)
    for index, defect in enumerate(defects):
        if not isinstance(defect, Mapping):
            ungrounded.append(f"defect[{index}]:not_object")
            continue
        description = str(defect.get("description") or defect.get("defect") or defect.get("defect_type") or "").strip()
        if not description or not _claim_text_is_grounded(description, raw_ids | set(re.findall(r"[a-z0-9]+", _clean_unicode(raw_source_text).casefold()))):
            ungrounded.append(f"defect:{description or '<missing>'}")
        else:
            grounded_defects.append(description)
        claimed_id = defect.get("door_id")
        if claimed_id not in (None, "") and _door_id_canonical(claimed_id) not in raw_ids:
            ungrounded.append(f"defect_door_id:{claimed_id}")
    unique = tuple(sorted(set(ungrounded)))
    return GroundingReport(not unique, "PASS" if not unique else "HOLD: UNGROUNDED_LLM_CLAIM", unique, tuple(grounded_ids), tuple(grounded_defects))


def assert_llm_grounding_passed(report: GroundingReport) -> None:
    if not isinstance(report, GroundingReport) or report.passed is not True or report.ungrounded_claims:
        raise LLMGroundingError("HOLD: UNGROUNDED_LLM_CLAIM")

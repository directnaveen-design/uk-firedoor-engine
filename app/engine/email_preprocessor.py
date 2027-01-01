"""Email pre-processor for FDEST intake: thread/quote stripping, signature image filtering,
attachment classification, and external-link-only detection.
"""
from __future__ import annotations

import re
from typing import Any

# Strip subject prefixes recursively (Fwd:, Re:, FW:, etc.)
_SUBJECT_PREFIX_RE = re.compile(r"^(?:\s*(?:fwd?|re|aw|wg)\s*:\s*)+", re.IGNORECASE)

# Split markers where quoted history or forwarded message blocks start
_QUOTE_SPLIT_PATTERNS = (
    re.compile(r"(?im)^\s*-----+\s*Original Message\s*-----+\s*$"),
    re.compile(r"(?im)^\s*-----+\s*Forwarded [Mm]essage\s*-----+\s*$"),
    re.compile(r"(?im)^\s*On\s+.{5,160}\bwrote\s*:\s*$"),
    re.compile(r"(?im)^\s*From:\s+.+\n\s*(?:Sent|Date):\s+.+\n\s*To:\s+"),
    re.compile(r"(?im)^\s*Begin forwarded message:\s*$"),
    re.compile(r"(?im)^\s*_{10,}\s*\n\s*(?:From|Sent|Date|Subject):"),
)

# UK corporate email boilerplate disclaimers / confidentiality footers
_DISCLAIMER_PATTERNS = (
    re.compile(
        r"(?is)\n\s*(?:CONFIDENTIALITY NOTICE|DISCLAIMER|IMPORTANT NOTICE|LEGAL NOTICE|"
        r"This (?:email|e-mail|message|communication) (?:and any attachments )?(?:is|are) "
        r"(?:intended (?:only|solely)|confidential|privileged)|"
        r"Please consider the environment before printing|"
        r"Registered (?:in England|Office|Company No\.?)|"
        r"VAT (?:Reg(?:istration)?\.?\s*(?:No\.?|Number)?\s*[:=]?\s*(?:GB)?\s*\d{9})\b.*$).*$"
    ),
)

_TAIL_RATE_HINT_RE = re.compile(
    r"(?i)(?:£\s*\d|\d+(?:\.\d+)?\s*%\s*(?:markup|vat|discount)|"
    r"\b(?:addendum|supersedes?|rate[\s_-]*card|discount|rebate|credit\s+note|hourly\s+rate|site\s+fee)\b)"
)

# External file-transfer links (used to detect link-only emails with zero survey attachments)
_EXTERNAL_LINK_RE = re.compile(
    r"https?://(?:[\w.-]*\.)?"
    r"(?:drive\.google\.com|docs\.google\.com|wetransfer\.com|we\.tl|"
    r"sharepoint\.com|1drv\.ms|onedrive\.live\.com|dropbox\.com|box\.com|filemail\.com)"
    r"[^\s<>'\"]*",
    re.IGNORECASE,
)

# Inline signature / social-icon image heuristics
_INLINE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"}
_SIGNATURE_IMAGE_NAME_RE = re.compile(
    r"(?i)(?:^|[_.\-/])(?:logo|banner|icon|social|linkedin|twitter|facebook|instagram|"
    r"youtube|signature|sig|footer|badge|award|iso|accred|image0\d{2}|outlook|cid)"
)
_SIGNATURE_MAX_BYTES = 80 * 1024  # <= 80 KB inline images are almost always email signature chrome

from app.engine.deterministic_parser import SPREADSHEET_SURVEY_EXTS, SUPPORTED_SURVEY_EXTS

_SURVEY_EXTS = SUPPORTED_SURVEY_EXTS
_SPREADSHEET_EXTS = SPREADSHEET_SURVEY_EXTS
_RATE_CARD_NAME_RE = re.compile(r"(?i)(?<![a-z0-9])(?:rate[\s_-]*card|pricing|tariff|schedule[\s_-]*of[\s_-]*rates|price[\s_-]*list)(?![a-z0-9])")
_SOR_TOKEN_RE = re.compile(r"(?i)(?<![a-z0-9])sor(?![a-z0-9])")
_ADDENDUM_NAME_RE = re.compile(r"(?i)(?<![a-z0-9])(?:addendum|revision|rev[\s_-]*\d+|amendment|clarification|superseded)(?![a-z0-9])")

# Generic greeting / sender-handle blocklist (never treat as client company name)
GENERIC_CLIENT_HANDLES = frozenset({
    "team", "hi team", "hello team", "all", "admin", "info", "sales", "support",
    "office", "hello", "hi", "dear", "sir", "madam", "estimating", "enquiries",
    "accounts", "noreply", "no-reply", "uk fire contractor", "unknown", "n/a", "na",
})


def strip_subject_prefixes(subject: str | None) -> str:
    """Remove stacked Re:/Fwd:/FW: prefixes without discarding site names."""
    cleaned = str(subject or "").strip()
    cleaned = _SUBJECT_PREFIX_RE.sub("", cleaned).strip()
    return re.sub(r"\s+", " ", cleaned)


def is_generic_client_handle(name: str | None) -> bool:
    """Return True for greeting/handle fallbacks like 'Team' or 'Hi Team'."""
    norm = re.sub(r"[^a-z0-9 ]+", " ", str(name or "").casefold())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return True
    if norm in GENERIC_CLIENT_HANDLES:
        return True
    if re.fullmatch(r"(?:hi|hello|dear)\s+(?:all|team|there|estimating|sir|madam)", norm):
        return True
    return False


def sanitize_email_text(raw_email: str | None, *, max_active_chars: int = 40000) -> dict[str, Any]:
    """Strip quoted chains, '>' replies, and boilerplate disclaimers safely.

    Never raises 422 on long email chains; records truncation/stripping metadata instead.
    """
    text = str(raw_email or "").replace("\r\n", "\n").replace("\r", "\n")
    original_len = len(text)
    stripped_quote_chain = False
    stripped_disclaimer = False
    stripped_tail = ""

    # Strip quoted reply blocks starting at the earliest recognized chain separator
    earliest_cut = len(text)
    for pattern in _QUOTE_SPLIT_PATTERNS:
        m = pattern.search(text)
        if m and m.start() < earliest_cut and m.start() > 0:
            earliest_cut = m.start()
    if earliest_cut < len(text):
        stripped_tail += "\n" + text[earliest_cut:]
        text = text[:earliest_cut]
        stripped_quote_chain = True

    # Preserve an explicit Subject: header line from the active message ONLY (never quoted chains)
    subject_line = ""
    subj_match = re.search(r"(?im)^\s*subject\s*:\s*([^\n]+)", text)
    if subj_match:
        subject_line = strip_subject_prefixes(subj_match.group(1))

    # Remove individual '>' quoted lines
    kept_lines = []
    removed_gt = False
    for line in text.split("\n"):
        if re.match(r"^\s*>", line):
            removed_gt = True
            continue
        kept_lines.append(line)
    if removed_gt:
        stripped_quote_chain = True
    text = "\n".join(kept_lines)

    # Strip corporate disclaimers/legal footers
    disclaimer_tail = ""
    for pattern in _DISCLAIMER_PATTERNS:
        m = pattern.search(text)
        if m and m.start() > 0:
            disclaimer_tail += "\n" + text[m.start():]
            text = text[:m.start()]
            stripped_disclaimer = True

    stripped_disclaimer_has_rate_hint = bool(disclaimer_tail and _TAIL_RATE_HINT_RE.search(disclaimer_tail))

    # Detect external transfer links across BOTH raw and active text (so forwarded links are visible)
    external_links = list(dict.fromkeys(_EXTERNAL_LINK_RE.findall(str(raw_email or ""))))

    # Normalize excessive blank lines and bound length cleanly (never fail with HTTP 422)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    truncated = len(text) > max_active_chars
    if truncated:
        text = text[:max_active_chars]

    return {
        "clean_text": text,
        "subject": subject_line,
        "original_length": original_len,
        "clean_length": len(text),
        "stripped_quote_chain": stripped_quote_chain,
        "stripped_disclaimer": stripped_disclaimer,
        "stripped_disclaimer_has_rate_hint": stripped_disclaimer_has_rate_hint,
        "stripped_tail_has_rate_hint": bool(stripped_tail and _TAIL_RATE_HINT_RE.search(stripped_tail)),
        "truncated": truncated,
        "external_links": external_links,
    }


def classify_attachments(
    attachments: list[dict[str, Any]] | None,
    email_text: str | None = None,
) -> dict[str, Any]:
    """Separate survey files from rate cards, addenda, and ignored signature images.

    Detects link-only emails (Google Drive / SharePoint / WeTransfer with 0 survey files)
    and returns a structured HOLD_MISSING_ATTACHMENT decision.
    """
    sanitized = sanitize_email_text(email_text)
    items = attachments or []

    survey_files: list[dict[str, Any]] = []
    rate_cards: list[dict[str, Any]] = []
    addenda: list[dict[str, Any]] = []
    ignored_inline_images: list[str] = []
    other_files: list[str] = []
    malformed_meta = False

    for att in items:
        if not isinstance(att, dict):
            malformed_meta = True
            other_files.append("malformed-attachment-entry")
            continue
        filename = str(att.get("filename") or att.get("name") or "").strip()
        lower_name = filename.casefold()
        ext = ""
        if "." in lower_name:
            ext = "." + lower_name.rsplit(".", 1)[1]
        content_type = str(att.get("content_type") or att.get("mime_type") or "").casefold()
        raw_size = att.get("size_bytes") if att.get("size_bytes") is not None else att.get("size")
        try:
            size_bytes = int(raw_size or 0) if not isinstance(raw_size, bool) else -1
            if size_bytes < 0:
                malformed_meta = True
                size_bytes = 0
        except (TypeError, ValueError):
            malformed_meta = True
            size_bytes = 0
        is_inline = bool(att.get("is_inline") or att.get("disposition") == "inline")

        is_image = ext in _INLINE_IMAGE_EXTS or content_type.startswith("image/")
        if is_image and (
            is_inline
            or (0 < size_bytes <= _SIGNATURE_MAX_BYTES)
            or bool(_SIGNATURE_IMAGE_NAME_RE.search(lower_name))
        ):
            ignored_inline_images.append(filename or "inline-image")
            continue

        if ext in _SURVEY_EXTS:
            if _RATE_CARD_NAME_RE.search(filename) or (ext in _SPREADSHEET_EXTS and _SOR_TOKEN_RE.search(filename)):
                rate_cards.append(att)
            elif _ADDENDUM_NAME_RE.search(filename):
                addenda.append(att)
            else:
                survey_files.append(att)
        else:
            other_files.append(filename or "unknown-attachment")

    link_only = (len(survey_files) == 0 and len(addenda) == 0 and bool(sanitized["external_links"]))
    missing_attachment = (len(survey_files) == 0 and len(addenda) == 0)
    if malformed_meta:
        hold_code = "HOLD_MALFORMED_ATTACHMENT_META"
    elif link_only or (items and missing_attachment):
        hold_code = "HOLD_MISSING_ATTACHMENT"
    else:
        hold_code = None

    return {
        "survey_files": survey_files,
        "rate_card_files": rate_cards,
        "addenda_files": addenda,
        "ignored_inline_images": ignored_inline_images,
        "other_files": other_files,
        "external_links": sanitized["external_links"],
        "link_only_email": link_only,
        "hold_code": hold_code,
        "malformed_meta": malformed_meta,
        "multiple_surveys": len(survey_files) > 1,
        "has_separate_rate_card": bool(rate_cards),
        "has_addenda": bool(addenda),
    }


_SNAPSHOT_ROLES = (
    ("rate_card", _RATE_CARD_NAME_RE),
    ("addendum", _ADDENDUM_NAME_RE),
)


def snapshot_attachments_meta(
    attachments: list[dict[str, Any]] | None,
    *,
    max_items: int = 50,
    scrub: Any = None,
) -> list[dict[str, Any]] | None:
    """Return a bounded, PII-scrubbed attachment snapshot for persistence (P1-02).

    ``None`` is returned when the caller supplied no attachment metadata so the
    column stays untouched and legacy payloads remain backward compatible.
    """
    if attachments is None:
        return None
    if not isinstance(attachments, list):
        return []
    clean: list[dict[str, Any]] = []
    for att in attachments[:max_items]:
        if not isinstance(att, dict):
            clean.append({"filename": "malformed-attachment-entry", "role": "malformed"})
            continue
        filename = str(att.get("filename") or att.get("name") or "").strip()
        if scrub is not None:
            filename = scrub(filename)
        lower_name = filename.casefold()
        extension = "." + lower_name.rsplit(".", 1)[1] if "." in lower_name else ""
        role = "other"
        for label, pattern in _SNAPSHOT_ROLES:
            if pattern.search(lower_name):
                role = label
                break
        if role == "other" and extension in _SURVEY_EXTS:
            role = "survey"
        elif role == "other" and (extension in _INLINE_IMAGE_EXTS or str(att.get("content_type") or "").casefold().startswith("image/")):
            role = "inline_image"
        raw_size = att.get("size_bytes") if att.get("size_bytes") is not None else att.get("size")
        try:
            size_bytes = int(raw_size or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        clean.append({
            "filename": filename[:200],
            "extension": extension[:10],
            "role": role,
            "size_bytes": max(0, size_bytes),
            "content_type": str(att.get("content_type") or att.get("mime_type") or "")[:120],
            "is_inline": bool(att.get("is_inline") or att.get("disposition") == "inline"),
        })
    return clean

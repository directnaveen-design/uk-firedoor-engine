"""Recursive PII and credential scrubbing for telemetry and operator messages."""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
POSTCODE_RE = re.compile(r"(?i)\b(?:GIR\s?0AA|(?:[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}))\b")
PHONE_RE = re.compile(r"(?<!\w)(?:\+44\s?\(?0?\)?|0)(?:[\s().-]?\d){9,10}(?!\w)")
RESIDENT_LABEL_RE = re.compile(r"(?i)\b((?:resident|occupant|tenant|patient|service user)\s*[:=-]\s*)[A-Z][A-Za-z’' -]{1,60}")
RESIDENT_TITLE_RE = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Mx|Dr)\.?\s+[A-Z][a-z]+(?:[’'-][A-Z]?[a-z]+)?(?:\s+[A-Z][a-z]+(?:[’'-][A-Z]?[a-z]+)?){0,2}\b")
SENSITIVE_CONTEXT_RE = re.compile(r"(?i)\b(?:dementia|elderly|wheelchair(?:[- ]bound)?|alzheimer(?:'s)?|disabled resident|mobility impairment|medical condition|vulnerab(?:le|ility))\b")
SECRET_PATTERNS = (
    re.compile(r"\bsb_secret_[A-Za-z0-9_-]+\b"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]+\b", re.IGNORECASE),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{1,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{1,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
    re.compile(r"\bbot\d+:[A-Za-z0-9_-]+\b"),
)

def scrub_text(value: str) -> str:
    text = str(value)
    # Remove URL query contents while retaining the non-sensitive URL path.
    def clean_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "[REDACTED_QUERY]" if parts.query else "", ""))
        except ValueError:
            return "[REDACTED_URL]"
    text = re.sub(r"https?://[^\s]+", clean_url, text, flags=re.IGNORECASE)
    text = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = POSTCODE_RE.sub("[REDACTED_POSTCODE]", text)
    text = PHONE_RE.sub("[REDACTED_PHONE]", text)
    text = RESIDENT_LABEL_RE.sub(r"\1[REDACTED_PERSON]", text)
    text = RESIDENT_TITLE_RE.sub("[REDACTED_PERSON]", text)
    text = SENSITIVE_CONTEXT_RE.sub("[REDACTED_SENSITIVE_CONTEXT]", text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED_SECRET]", text)
    return text

def scrub(value):
    """Recursively scrub strings in mappings/sequences without mutating the input."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {scrub_text(str(k)): scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub(v) for v in value)
    return value

def before_send(event, hint=None):
    try:
        safe = scrub(event)
        if not isinstance(safe, dict):
            return None
        # Arbitrary request/context/extra payloads can contain resident names,
        # survey text, raw email bodies, or PDF-derived content that regexes cannot identify.
        for key in ("request", "user", "contexts", "extra", "breadcrumbs"):
            safe.pop(key, None)
        if safe.get("message"):
            safe["message"] = "[REDACTED_EVENT_MESSAGE]"
        logentry = safe.get("logentry")
        if isinstance(logentry, dict) and logentry.get("message"):
            logentry["message"] = "[REDACTED_LOG_MESSAGE]"
            logentry.pop("params", None)
        exception = safe.get("exception")
        if isinstance(exception, dict):
            for item in exception.get("values", []):
                if isinstance(item, dict):
                    item["value"] = "[REDACTED_EXCEPTION_MESSAGE]"
                    stack = item.get("stacktrace")
                    if isinstance(stack, dict):
                        for frame in stack.get("frames", []):
                            if isinstance(frame, dict):
                                frame.pop("vars", None)
                                frame.pop("pre_context", None)
                                frame.pop("post_context", None)
        return safe
    except Exception:
        # Fail closed: never send an event if sanitisation itself fails.
        return None

def before_breadcrumb(crumb, hint=None):
    # Breadcrumbs are free-form and may contain resident names or survey-derived data.
    # Drop them rather than claim that regex-only scrubbing can identify every name.
    return None

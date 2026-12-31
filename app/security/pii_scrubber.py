"""Recursive PII and credential scrubbing for telemetry and operator messages."""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
POSTCODE_RE = re.compile(r"(?i)\b(?:GIR\s?0AA|(?:[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}))\b")
PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:"
    r"(?:\+|00)\s?44[\s()./-]*(?:\(0\)[\s()./-]*)?(?:\d[\s()./-]{0,3}){8,9}\d"
    r"|\(\s*0\d{2,5}\s*\)(?:[\s./-]{0,3}\d){5,8}"
    r"|0(?:[\s()./-]{0,3}\d){9,10}"
    r")(?!\w)"
)
NHS_RE = re.compile(
    r"(?i)\b(?:nhs\s*(?:no\.?|number|#)?\s*[:=]?\s*)?\d{3}[\s-]\d{3}[\s-]\d{4}\b"
)
UK_NINO_RE = re.compile(r"(?i)\b(?!BG|GB|NK|KN|TN|NT|ZZ)[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z]\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b")
UK_SORT_CODE_RE = re.compile(r"\b(?:sort\s*code\s*[:=]?\s*)?\d{2}-\d{2}-\d{2}\b", re.IGNORECASE)
UK_BANK_ACCT_RE = re.compile(r"(?i)\b((?:account|acct)\s*(?:no\.?|number|#)?\s*[:=]?\s*)\d{8}\b")
DOB_RE = re.compile(r"(?i)\b((?:d\.?o\.?b\.?|date\s+of\s+birth)\s*[:=]?\s*)\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b")

_UPPER = r"[A-ZÀ-ÖØ-ÞŶŴŸĀĂĄĆĈĊČĎĐĒĔĖĘĚĜĞĠĢĤĦĨĪĬĮİĴĶĹĻĽĿŁŃŅŇŊŌŎŐŒŔŖŘŚŜŞŠŢŤŦŨŪŬŮŰŲŴŶŹŻŽ]"
_NAME_CHAR = r"[A-Za-zÀ-ÖØ-öø-ÿĀ-žḀ-ỿ'’-]"
_CAP_TOKEN = rf"{_UPPER}{_NAME_CHAR}{{0,29}}(?:\.)?"
_NAME_SEQ = rf"{_CAP_TOKEN}(?:\s+{_CAP_TOKEN}){{0,3}}"
_ANY_NAME_TOKEN = rf"{_NAME_CHAR}{{2,29}}"

# Labelled resident/contact PII (case-insensitive label, supports accented/hyphenated/apostrophe names)
RESIDENT_LABEL_RE = re.compile(
    rf"(?i:\b(?:resident|occupant|occupier|tenant|patient|service\s+user|contact|key\s+held\s+by|"
    rf"keyholder|homeowner|caretaker|carer|landlord|fao|c/o|attn|attention|reported\s+by)\s*[:=]\s*)"
    rf"{_NAME_SEQ}(?!\w)"
)
# Flat/unit label directly followed by a capitalized person name (e.g. "Flat 4: Mary-Jane O'Connor")
FLAT_LABEL_NAME_RE = re.compile(
    rf"(?i:\b(?:flat|apt|apartment)\s+\d+[A-Za-z]?\s*[:\-–—]\s*)"
    rf"{_CAP_TOKEN}\s+{_CAP_TOKEN}(?!\w)"
)
# Unlabelled context phrase + strictly capitalized name (prevents "contact site manager" false positives)
RESIDENT_CONTEXT_NAME_RE = re.compile(
    rf"(?i:\b(?:call|speak\s+to|ask\s+for|spoke\s+(?:to|with)|reported\s+by|tenant|resident|occupant|occupier|"
    rf"caretaker|keyholder|homeowner|carer|contact|landlord)\s+)"
    rf"({_CAP_TOKEN}(?:\s+{_CAP_TOKEN}){{1,3}})(?!\w)"
)
RESIDENT_TITLE_RE = re.compile(
    rf"(?i:\b(?:mr|mrs|ms|miss|mx|dr)\.?)\s+"
    rf"(?:[A-Za-z]\.\s+)?"
    rf"{_ANY_NAME_TOKEN}(?:\s+{_ANY_NAME_TOKEN}){{0,2}}(?![A-Za-zÀ-ÖØ-öø-ÿ])"
)
# Catch remaining standalone capitalized multi-part surname after redacted person (defense-in-depth)
SENSITIVE_CONTEXT_RE = re.compile(
    r"(?i)\b(?:"
    r"dementia|severe\s+dementia|elderly|wheelchair(?:[- ]bound|\s+mobility|\s+user)?|alzheimer(?:'s)?|"
    r"disabled(?!\s+(?:closer|alarm|lock|sensor|latch|hold[- ]open))|"
    r"mobility\s+(?:impairment|issue|aid|scooter)|non[- ]ambulant|"
    r"medical\s+condition|vulnerab(?:le|ility)|frail|"
    r"hard\s+of\s+hearing|hearing\s+impaired|visually\s+impaired|blind|deaf|"
    r"oxygen(?:\s+(?:user|therapy|cylinder|concentrator))?|cpap|"
    r"housebound|bed[- ]?(?:ridden|bound)|hoard(?:er|ing)|"
    r"mental\s+health|autis(?:m|tic)|epileps(?:y|tic)|copd|stroke|diabet(?:ic|es)|"
    r"cancer|carer|peep|personal\s+emergency\s+evacuation\s+plan|"
    r"medication|learning\s+disabilit(?:y|ies)|memory\s+loss|safeguarding|"
    r"evacuation\s+chair|palliative|dialysis|parkinson(?:'s)?|hospitali[sz]ed"
    r")\b"
)
UNIT_REF_RE = re.compile(r"(?i)\b(?:flat|apt|apartment|unit)\s+\d+[A-Za-z]?\b")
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

# Common non-person words that may appear capitalized after trigger verbs (avoid false positives)
_NON_PERSON_FIRST_WORDS = frozenset({
    "site", "office", "building", "estate", "block", "door", "fire", "team",
    "manager", "contractor", "client", "reception", "back", "tomorrow", "today",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "access", "keys", "key", "code", "level", "floor", "ground", "first", "second",
    "bs", "en", "fd", "ei", "as", "if", "to", "in", "on", "at", "no", "not",
})


def _replace_context_name(match: re.Match[str]) -> str:
    full = match.group(0)
    name = match.group(1)
    first_word = re.split(r"[\s'-]+", name.strip(), maxsplit=1)[0].casefold()
    if first_word in _NON_PERSON_FIRST_WORDS:
        return full
    prefix = full[: full.rfind(name)]
    return f"{prefix}[REDACTED_PERSON]"


def _replace_flat_label_name(match: re.Match[str]) -> str:
    full = match.group(0)
    m_sep = re.search(r"[:\-–—]\s*", full)
    if not m_sep:
        return full
    name = full[m_sep.end():]
    first_word = re.split(r"[\s'-]+", name.strip(), maxsplit=1)[0].casefold()
    if first_word in _NON_PERSON_FIRST_WORDS:
        return full
    return f"{full[:m_sep.end()]}[REDACTED_PERSON]"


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
    text = NHS_RE.sub("[REDACTED_PII]", text)
    text = UK_NINO_RE.sub("[REDACTED_PII]", text)
    text = UK_SORT_CODE_RE.sub("[REDACTED_PII]", text)
    text = UK_BANK_ACCT_RE.sub(r"\1[REDACTED_PII]", text)
    text = DOB_RE.sub(r"\1[REDACTED_PII]", text)
    text = RESIDENT_LABEL_RE.sub(lambda m: f"{m.group(0).split(':', 1)[0].split('=', 1)[0]}{':' if ':' in m.group(0) else '='} [REDACTED_PERSON]", text)
    text = FLAT_LABEL_NAME_RE.sub(_replace_flat_label_name, text)
    text = RESIDENT_CONTEXT_NAME_RE.sub(_replace_context_name, text)
    text = RESIDENT_TITLE_RE.sub("[REDACTED_PERSON]", text)
    # Scrub Art. 9 medical/vulnerability terms and mask associated Flat/Apt numbers in the same clause/sentence.
    scrubbed_lines = []
    for line in text.split("\n"):
        if SENSITIVE_CONTEXT_RE.search(line):
            clauses = re.split(r"([.;]+)", line)
            for idx in range(0, len(clauses), 2):
                if SENSITIVE_CONTEXT_RE.search(clauses[idx]):
                    clauses[idx] = SENSITIVE_CONTEXT_RE.sub("[REDACTED_SENSITIVE_CONTEXT]", clauses[idx])
                    clauses[idx] = UNIT_REF_RE.sub("[REDACTED_UNIT]", clauses[idx])
            line = "".join(clauses)
        scrubbed_lines.append(line)
    text = "\n".join(scrubbed_lines)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED_SECRET]", text)
    return text

def scrub(value):
    """Recursively scrub strings in mappings/sequences without mutating the input."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        has_sensitive = any(isinstance(v, str) and SENSITIVE_CONTEXT_RE.search(v) for v in value.values())
        out = {}
        for k, v in value.items():
            sk = scrub_text(str(k))
            sv = scrub(v)
            if has_sensitive and isinstance(sv, str) and str(k).lower() in {"floor", "location", "room", "full_location"}:
                sv = UNIT_REF_RE.sub("[REDACTED_UNIT]", sv)
            out[sk] = sv
        return out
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

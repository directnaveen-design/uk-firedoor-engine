import asyncio
import hashlib
import io
import os
import re
from pypdf import PdfReader, PdfWriter

# Switch to "paid" in Railway environment variables once paid API keys are active
API_TIER = os.getenv("API_TIER", "free").strip().lower()
CHUNK_CONCURRENCY = 3 if API_TIER == "paid" else 1
CHUNK_GAP_SECONDS = 1.0 if API_TIER == "paid" else 8.0
MAX_NVIDIA_MODELS = 4 if API_TIER == "paid" else 2

TRIAL_MAX_PAGES = 20
TRIAL_MAX_DOORS = 15


def compute_pdf_sha256(pdf_bytes: bytes) -> str:
    """Returns hex SHA-256 digest of the raw PDF bytes for duplicate detection."""
    return hashlib.sha256(pdf_bytes or b"").hexdigest()


def slice_pdf_for_trial(pdf_bytes: bytes, max_pages: int = TRIAL_MAX_PAGES) -> tuple[bytes, int]:
    """Slices PDF to the first max_pages so free trial jobs make only 1 primary API request."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    orig_pages = len(reader.pages)
    if orig_pages <= max_pages:
        return pdf_bytes, orig_pages

    writer = PdfWriter()
    for idx in range(max_pages):
        writer.add_page(reader.pages[idx])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue(), orig_pages


def smart_extract_text_and_density(chunk_bytes: bytes, start_page: int) -> tuple[str, bool]:
    """
    Extracts selectable text from a PDF chunk and determines whether text density
    is sufficient for text-only LLM inference, avoiding Vision API routing when
    only 1-2 cover or divider pages lack selectable text.
    """
    reader = PdfReader(io.BytesIO(chunk_bytes))
    total = len(reader.pages)
    if total == 0:
        return "", False

    pages_txt = []
    text_rich_pages = 0
    sparse_pages = 0

    for idx, page in enumerate(reader.pages):
        txt = (page.extract_text() or "").strip()
        if len(txt) >= 30:
            text_rich_pages += 1
        else:
            sparse_pages += 1
        if txt:
            pages_txt.append(f"--- PAGE {start_page + idx} ---\n{txt}")

    full_text = "\n\n".join(pages_txt)
    ratio = text_rich_pages / total
    sufficient = (
        (len(full_text) >= 40 and sparse_pages == 0)
        or (len(full_text) >= 1200 and sparse_pages <= 2)
        or (len(full_text) >= 200 and ratio >= 0.60)
        or (total <= 2 and len(full_text) >= 60)
    )
    return full_text, sufficient


def parse_email_rates_local(email_text: str, defaults: dict) -> tuple[dict, bool]:
    """
    Local regex extractor for hourly_rate, material_markup, setup_fee_gbp, and vat_rate.
    Returns (rates_dict, safe_to_skip_llm).
    """
    txt = (email_text or "").strip()
    out = dict(defaults)
    if not txt:
        return out, True

    found_any = False

    # 1. Hourly rate e.g. "£55/hr", "£60 per hour", "joiner rate: 52.50"
    m_hr = re.search(
        r"(?:£\s*(\d{2,3}(?:\.\d{1,2})?)\s*(?:/\s*hr|/\s*hour|per\s+hour|p/h|ph)\b|"
        r"\b(?:hourly|joiner|labour|carpenter)\s*(?:rate)?\s*[:=-]?\s*£?\s*(\d{2,3}(?:\.\d{1,2})?))",
        txt,
        flags=re.IGNORECASE,
    )
    if m_hr:
        val = float(m_hr.group(1) or m_hr.group(2))
        if 10.0 <= val <= 500.0:
            out["hourly_rate"] = val
            found_any = True

    # 2. Material markup e.g. "15% markup", "markup: 20%", "materials 12.5%"
    m_mk = re.search(
        r"(?:(\d{1,2}(?:\.\d{1,2})?)\s*%\s*(?:material\s*)?markup|"
        r"\bmarkup\s*[:=-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%)",
        txt,
        flags=re.IGNORECASE,
    )
    if m_mk:
        val = float(m_mk.group(1) or m_mk.group(2)) / 100.0
        if 0.0 <= val <= 1.0:
            out["material_markup"] = val
            found_any = True

    # 3. Setup / site / prelim fee e.g. "site fee £250", "setup: £150"
    m_sf = re.search(
        r"\b(?:site|setup|set-up|prelims?|admin)\s*(?:fee|charge|cost)?\s*[:=-]?\s*£\s*(\d{1,5}(?:\.\d{1,2})?)",
        txt,
        flags=re.IGNORECASE,
    )
    if m_sf:
        val = float(m_sf.group(1))
        if 0.0 <= val <= 50000.0:
            out["setup_fee_gbp"] = val
            found_any = True

    # 4. VAT rate e.g. "VAT 20%", "0% VAT"
    m_vt = re.search(
        r"(?:\bvat\s*[:=-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%|(\d{1,2}(?:\.\d{1,2})?)\s*%\s*vat\b)",
        txt,
        flags=re.IGNORECASE,
    )
    if m_vt:
        val = float(m_vt.group(1) or m_vt.group(2)) / 100.0
        if 0.0 <= val <= 0.50:
            out["vat_rate"] = val
            found_any = True

    has_rate_hint = bool(re.search(r"[£%]|\b(?:rate|markup|fee|prelim|vat)\b", txt, flags=re.IGNORECASE))
    skip_llm = found_any or (not has_rate_hint)
    return out, skip_llm


async def run_chunks_with_pacing(coro_factories: list) -> list:
    """
    Executes chunk coroutines sequentially with CHUNK_GAP_SECONDS in free mode,
    or concurrently in paid mode.
    """
    if API_TIER == "paid":
        return await asyncio.gather(*(fn() for fn in coro_factories), return_exceptions=True)

    results = []
    for idx, fn in enumerate(coro_factories):
        if idx > 0:
            await asyncio.sleep(CHUNK_GAP_SECONDS)
        try:
            res = await fn()
            results.append(res)
        except Exception as exc:
            results.append(exc)
    return results


def apply_trial_cap(
    failed_doors: list,
    passed_doors: list,
    no_access_doors: list,
    excluded_doors: list,
    reasons: list[str],
    orig_pages: int,
) -> tuple[list, list, list, list, list[str]]:
    """Caps total doors to TRIAL_MAX_DOORS and prepends a trial notice to review reasons."""
    total_found = len(failed_doors) + len(passed_doors) + len(no_access_doors) + len(excluded_doors)
    capped_failed = failed_doors[:TRIAL_MAX_DOORS]
    rem = max(0, TRIAL_MAX_DOORS - len(capped_failed))
    capped_passed = passed_doors[:rem]
    rem = max(0, rem - len(capped_passed))
    capped_na = no_access_doors[:rem]
    rem = max(0, rem - len(capped_na))
    capped_excl = excluded_doors[:rem]

    banner = (
        f"FREE TRIAL SAMPLE (Capped at {TRIAL_MAX_DOORS} doors / first {TRIAL_MAX_PAGES} of {orig_pages} pages; "
        f"{total_found} doors detected in sample window) — Upgrade to unlock full tender schedule."
    )
    return capped_failed, capped_passed, capped_na, capped_excl, [banner] + list(reasons)


def merge_same_page_failed_door(existing_door: dict, new_door: dict, standard_labour_fn) -> bool:
    """
    Merges a second defect row for the same (door_id, floor, page) into existing_door.
    Returns True if new distinct materials or findings were merged, or False if it was
    an overlapping chunk paraphrase with identical materials.
    """
    existing_mats = existing_door.get("materials") or []
    new_mats = new_door.get("materials") or []

    existing_sigs = {
        (str(m.get("part_code") or "").upper(), str(m.get("part_needed") or "").lower())
        for m in existing_mats
    }
    added_any_mat = False
    for m in new_mats:
        sig = (str(m.get("part_code") or "").upper(), str(m.get("part_needed") or "").lower())
        if sig not in existing_sigs:
            existing_mats.append(m)
            existing_sigs.add(sig)
            added_any_mat = True

    if not added_any_mat:
        return False

    # Merge defect and remedial text cleanly
    old_def = str(existing_door.get("defect") or "").strip()
    new_def = str(new_door.get("defect") or "").strip()
    if new_def and new_def.lower() not in old_def.lower():
        existing_door["defect"] = f"{old_def}; {new_def}" if old_def else new_def

    old_rem = str(existing_door.get("remedial_action") or "").strip()
    new_rem = str(new_door.get("remedial_action") or "").strip()
    if new_rem and new_rem.lower() not in old_rem.lower():
        existing_door["remedial_action"] = f"{old_rem}; {new_rem}" if old_rem else new_rem

    existing_door["materials"] = existing_mats
    existing_door["materials_summary"] = "; ".join(
        f"{m['qty']}x {m['part_needed']}" for m in existing_mats
    )
    existing_door["total_parts_gbp"] = round(
        sum(float(m.get("line_total_gbp") or 0.0) for m in existing_mats), 2
    )
    existing_door["is_unmapped"] = any(bool(m.get("is_unmapped")) for m in existing_mats)

    if existing_door.get("has_est_time") and new_door.get("has_est_time"):
        existing_door["labour_mins"] = min(
            600, int(existing_door.get("labour_mins") or 0) + int(new_door.get("labour_mins") or 0)
        )
    elif not existing_door.get("has_est_time"):
        existing_door["labour_mins"] = standard_labour_fn(existing_mats)

    return True



def count_scanned_pages(pdf_bytes: bytes) -> int:
    """Count pages with sparse (<30 chars) selectable text for hybrid billing telemetry."""
    if not pdf_bytes:
        return 0
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return sum(1 for page in reader.pages if len((page.extract_text() or "").strip()) < 30)

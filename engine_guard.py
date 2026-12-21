import asyncio
import hashlib
import io
import os
import re
from pypdf import PdfReader, PdfWriter

# API tier controls provider pacing only; memory tier independently controls parallelism.
API_TIER = os.getenv("API_TIER", "free").strip().lower()
MEMORY_TIER = (os.getenv("MEMORY_TIER") or "512mb").strip().lower()
_MEMORY_TIER_CONCURRENCY = {"512mb": 1, "1gb": 1, "2gb": 2, "4gb": 3, "8gb": 3}
CHUNK_CONCURRENCY = _MEMORY_TIER_CONCURRENCY.get(MEMORY_TIER, 1)
CHUNK_GAP_SECONDS = 1.0 if API_TIER == "paid" else 8.0
MAX_NVIDIA_MODELS = 4 if API_TIER == "paid" else 2

TRIAL_MAX_PAGES = 20
TRIAL_MAX_DOORS = 15

MAX_IMAGE_PIXELS = 25_000_000
MAX_PDF_IMAGE_PIXELS = 150_000_000
MAX_PAGE_DIMENSION_POINTS = 14_400
MAX_PAGE_AREA_POINTS_SQ = 100_000_000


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


def _resolved_object(value):
    """Resolve a PDF indirect object without decoding stream/image bytes."""
    if value is None:
        return None
    getter = getattr(value, "get_object", None)
    return getter() if callable(getter) else value


def _inspect_resources_for_images(resources, depth: int = 0, seen=None) -> tuple[bool, int]:
    """Return (contains_image, pixel_total) using XObject metadata only."""
    if depth > 8 or resources is None:
        return False, 0
    if seen is None:
        seen = set()
    try:
        resources = _resolved_object(resources)
        xobjects = _resolved_object(resources.get("/XObject")) if hasattr(resources, "get") else None
        if not xobjects:
            return False, 0
        found = False
        pixels = 0
        for reference in xobjects.values():
            obj = _resolved_object(reference)
            if obj is None:
                continue
            subtype = str(obj.get("/Subtype") or "")
            identity = getattr(reference, "idnum", None) or id(obj)
            if identity in seen:
                continue
            seen.add(identity)
            if subtype == "/Image":
                found = True
                try:
                    width = int(obj.get("/Width"))
                    height = int(obj.get("/Height"))
                except (TypeError, ValueError):
                    raise ValueError("PDFValidationError: Image XObject has invalid dimensions.")
                if width <= 0 or height <= 0:
                    raise ValueError("PDFValidationError: Image XObject has invalid dimensions.")
                image_pixels = width * height
                if image_pixels > MAX_IMAGE_PIXELS:
                    raise ValueError(
                        f"PDFValidationError: Single image exceeds {MAX_IMAGE_PIXELS} pixel limit."
                    )
                pixels += image_pixels
            elif subtype == "/Form":
                nested_found, nested_pixels = _inspect_resources_for_images(
                    obj.get("/Resources"), depth + 1, seen
                )
                found = found or nested_found
                pixels += nested_pixels
        return found, pixels
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"PDFValidationError: Unable to inspect PDF image metadata ({type(exc).__name__}).") from exc


def _resources_contain_image(resources, depth: int = 0) -> bool:
    """Compatibility wrapper used by scanned-page detection."""
    try:
        found, _pixels = _inspect_resources_for_images(resources, depth=depth)
        return found
    except Exception:
        return False


def validate_pdf_image_budgets(reader) -> None:
    """Reject pathological page geometry and image pixel budgets without decoding images."""
    total_pixels = 0
    for page_number, page in enumerate(reader.pages, 1):
        try:
            width = float(page.mediabox.width)
            height = float(page.mediabox.height)
        except Exception as exc:
            raise ValueError(f"PDFValidationError: Page {page_number} has invalid dimensions.") from exc
        if (
            not (0 < width <= MAX_PAGE_DIMENSION_POINTS)
            or not (0 < height <= MAX_PAGE_DIMENSION_POINTS)
            or width * height > MAX_PAGE_AREA_POINTS_SQ
        ):
            raise ValueError(f"PDFValidationError: Page {page_number} dimensions exceed allowed limits.")
        _found, page_pixels = _inspect_resources_for_images(page.get("/Resources"))
        total_pixels += page_pixels
        if total_pixels > MAX_PDF_IMAGE_PIXELS:
            raise ValueError(
                f"PDFValidationError: Cumulative PDF images exceed {MAX_PDF_IMAGE_PIXELS} pixel limit."
            )


def _page_has_image_content(page) -> bool:
    try:
        return _resources_contain_image(page.get("/Resources"))
    except Exception:
        return False


def smart_extract_text_and_density(chunk_bytes: bytes, start_page: int) -> tuple[str, bool]:
    """Blank divider pages are neutral; image-backed sparse pages use Vision routing."""
    reader = PdfReader(io.BytesIO(chunk_bytes))
    if not reader.pages:
        return "", False
    pages_txt = []
    rich_pages = 0
    scanned_pages = 0
    for idx, page in enumerate(reader.pages):
        txt = (page.extract_text() or "").strip()
        if len(txt) >= 30:
            rich_pages += 1
        elif _page_has_image_content(page):
            scanned_pages += 1
        if txt:
            pages_txt.append(f"--- PAGE {start_page + idx} ---\n{txt}")
    full_text = "\n\n".join(pages_txt)
    effective_pages = rich_pages + scanned_pages
    ratio = rich_pages / max(1, effective_pages)
    sufficient = (
        (len(full_text) >= 40 and scanned_pages == 0)
        or (len(full_text) >= 1200 and scanned_pages <= 2)
        or (len(full_text) >= 200 and ratio >= 0.60)
    )
    return full_text, sufficient


def parse_email_rates_local(email_text: str, defaults: dict) -> tuple[dict, bool]:
    """Parse independent commercial fields and identify locally confirmed values."""
    txt = (email_text or "").strip()
    out = dict(defaults)
    out.setdefault("site_fee_gbp", defaults.get("setup_fee_gbp", 0.0))
    out.setdefault("certification_fee_gbp", 0.0)
    detected = set()

    def assign(name: str, value: float, minimum: float, maximum: float, divisor: float = 1.0):
        value /= divisor
        if minimum <= value <= maximum:
            out[name] = value
            detected.add(name)

    if txt:
        match = re.search(
            r"(?:£\s*(\d{2,3}(?:\.\d{1,2})?)\s*(?:/\s*hr|/\s*hour|per\s+hour|p/h|ph)\b|"
            r"\b(?:hourly|joiner|labour|carpenter)\s*(?:rate)?\s*[:=-]?\s*£?\s*(\d{2,3}(?:\.\d{1,2})?))",
            txt, flags=re.IGNORECASE,
        )
        if match:
            assign("hourly_rate", float(match.group(1) or match.group(2)), 10.0, 500.0)
        match = re.search(
            r"(?:(\d{1,2}(?:\.\d{1,2})?)\s*%\s*(?:material\s*)?markup|"
            r"\bmarkup\s*[:=-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%)",
            txt, flags=re.IGNORECASE,
        )
        if match:
            assign("material_markup", float(match.group(1) or match.group(2)), 0.0, 1.0, 100.0)
        match = re.search(
            r"\b(?:site|setup|set-up|prelims?|admin)\s*(?:fee|charge|cost)?\s*[:=-]?\s*£\s*(\d{1,5}(?:\.\d{1,2})?)",
            txt, flags=re.IGNORECASE,
        )
        if match:
            assign("site_fee_gbp", float(match.group(1)), 0.0, 50000.0)
        cert_pattern = (
            r"(?:BM\s*TRADA|certification(?:\s+fee)?|certificate(?:\s+fee)?|Q[- ]?Mark)"
            r"[^\n£]{0,50}£\s*(\d{1,5}(?:\.\d{1,2})?)"
        )
        match = re.search(cert_pattern, txt, flags=re.IGNORECASE)
        if not match:
            cert_pattern_reverse = (
                r"£\s*(\d{1,5}(?:\.\d{1,2})?)\s*(?:for\s+)?"
                r"(?:BM\s*TRADA|certification|certificate|Q[- ]?Mark)"
            )
            match = re.search(cert_pattern_reverse, txt, flags=re.IGNORECASE)
        if match:
            assign("certification_fee_gbp", float(match.group(1)), 0.0, 50000.0)
        match = re.search(
            r"(?:\bvat\s*[:=-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%|(\d{1,2}(?:\.\d{1,2})?)\s*%\s*vat\b)",
            txt, flags=re.IGNORECASE,
        )
        if match:
            assign("vat_rate", float(match.group(1) or match.group(2)), 0.0, 0.50, 100.0)

    out["setup_fee_gbp"] = round(float(out.get("site_fee_gbp") or 0) + float(out.get("certification_fee_gbp") or 0), 2)
    out["_detected_fields"] = detected
    rate_hint = bool(re.search(
        r"[£%]|\b(?:rate|markup|fee|prelim|vat|BM\s*TRADA|certification|Q[- ]?Mark)\b",
        txt, flags=re.IGNORECASE,
    ))
    return out, not rate_hint


async def run_chunks_with_pacing(coro_factories: list) -> list:
    """Run sequentially by default; concurrency requires a dedicated memory-tier override."""
    if CHUNK_CONCURRENCY > 1:
        semaphore = asyncio.Semaphore(CHUNK_CONCURRENCY)
        async def bounded(fn):
            async with semaphore:
                return await fn()
        return await asyncio.gather(*(bounded(fn) for fn in coro_factories), return_exceptions=True)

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
    not_inspected_doors: list,
    excluded_doors: list,
    reasons: list[str],
    orig_pages: int,
) -> tuple[list, list, list, list, list, list[str]]:
    """Cap all five mutually exclusive states without collapsing NOT INSPECTED into NO ACCESS."""
    total_found = (
        len(failed_doors) + len(passed_doors) + len(no_access_doors)
        + len(not_inspected_doors) + len(excluded_doors)
    )
    capped_failed = failed_doors[:TRIAL_MAX_DOORS]
    rem = max(0, TRIAL_MAX_DOORS - len(capped_failed))
    capped_passed = passed_doors[:rem]
    rem = max(0, rem - len(capped_passed))
    capped_na = no_access_doors[:rem]
    rem = max(0, rem - len(capped_na))
    capped_not_inspected = not_inspected_doors[:rem]
    rem = max(0, rem - len(capped_not_inspected))
    capped_excl = excluded_doors[:rem]

    banner = (
        f"FREE TRIAL SAMPLE (Capped at {TRIAL_MAX_DOORS} doors / first {TRIAL_MAX_PAGES} of {orig_pages} pages; "
        f"{total_found} doors detected in sample window) — Upgrade to unlock full tender schedule."
    )
    return capped_failed, capped_passed, capped_na, capped_not_inspected, capped_excl, [banner] + list(reasons)


def merge_same_page_failed_door(existing_door: dict, new_door: dict, standard_labour_fn) -> bool:
    """Merge duplicate SKUs at max quantity; add only genuinely distinct identities."""
    old = existing_door.get("materials") or []
    incoming = new_door.get("materials") or []

    def signature(material):
        code = str(material.get("part_code") or "").strip().upper()
        desc = str(material.get("part_needed") or "").strip().lower()
        return code if code and code != "UNMAPPED" else desc

    by_sku = {signature(m): m for m in old if isinstance(m, dict) and signature(m)}
    changed = False
    added = False
    for material in incoming:
        if not isinstance(material, dict):
            continue
        sku = signature(material)
        if not sku:
            continue
        try:
            qty = max(1, int(material.get("qty") or 1))
        except (TypeError, ValueError):
            qty = 1
        current = by_sku.get(sku)
        if current is None:
            current = dict(material)
            old.append(current)
            by_sku[sku] = current
            changed = added = True
            continue
        try:
            current_qty = max(1, int(current.get("qty") or 1))
        except (TypeError, ValueError):
            current_qty = 1
        if qty > current_qty:
            current["qty"] = qty
            try:
                rate = float(current.get("unit_cost_gbp") or 0)
            except (TypeError, ValueError):
                rate = 0.0
            current["line_total_gbp"] = round(qty * rate, 2)
            changed = True
    if not changed:
        return False

    old_def = str(existing_door.get("defect") or "").strip()
    new_def = str(new_door.get("defect") or "").strip()
    if new_def and new_def.lower() not in old_def.lower():
        existing_door["defect"] = f"{old_def}; {new_def}" if old_def else new_def
    old_rem = str(existing_door.get("remedial_action") or "").strip()
    new_rem = str(new_door.get("remedial_action") or "").strip()
    if new_rem and new_rem.lower() not in old_rem.lower():
        existing_door["remedial_action"] = f"{old_rem}; {new_rem}" if old_rem else new_rem

    existing_door["materials"] = old
    existing_door["materials_summary"] = "; ".join(
        f"{m.get('qty', 1)}x {m.get('part_needed') or m.get('part_code') or 'UNMAPPED'}"
        for m in old if isinstance(m, dict)
    )
    existing_door["total_parts_gbp"] = round(
        sum(float(m.get("line_total_gbp") or 0) for m in old if isinstance(m, dict)), 2
    )
    existing_door["is_unmapped"] = any(bool(m.get("is_unmapped")) for m in old if isinstance(m, dict))
    if existing_door.get("has_est_time") and new_door.get("has_est_time"):
        old_mins = int(existing_door.get("labour_mins") or 0)
        new_mins = int(new_door.get("labour_mins") or 0)
        existing_door["labour_mins"] = min(600, old_mins + new_mins) if added else max(old_mins, new_mins)
    elif not existing_door.get("has_est_time"):
        existing_door["labour_mins"] = standard_labour_fn(old)
    return True



def count_scanned_pages(pdf_bytes: bytes) -> int:
    """Count sparse pages as scanned only when they contain an image XObject."""
    if not pdf_bytes:
        return 0
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return sum(
        1 for page in reader.pages
        if len((page.extract_text() or "").strip()) < 30 and _page_has_image_content(page)
    )
    """Count pages with sparse (<30 chars) selectable text for hybrid billing telemetry."""
    if not pdf_bytes:
        return 0
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return sum(1 for page in reader.pages if len((page.extract_text() or "").strip()) < 30)


# Explicit memory ceiling helpers for 512MB Render instances.
import gc as _gc


def bounded_page_batches(reader, batch_size: int = 10):
    """Yield bounded page-index batches; callers release each batch before continuing."""
    if batch_size < 1 or batch_size > 25:
        raise ValueError("batch_size must be between 1 and 25")
    total = len(reader.pages)
    for start in range(0, total, batch_size):
        yield range(start, min(total, start + batch_size))
        _gc.collect()


def collect_engine_memory() -> int:
    """Run a deterministic collection checkpoint after large PDF buffers are released."""
    return _gc.collect()

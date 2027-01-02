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
    """Compatibility wrapper used by scanned-page detection; fails closed on invalid metadata."""
    found, _pixels = _inspect_resources_for_images(resources, depth=depth)
    return found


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
    return _resources_contain_image(page.get("/Resources"))


def _page_image_area_ratio(page) -> tuple[bool, float]:
    """Return (has_image, pixel_to_page_area_ratio) using XObject metadata only."""
    try:
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        page_area = max(width * height, 1.0)
        found, image_pixels = _inspect_resources_for_images(page.get("/Resources"))
        if not found:
            return False, 0.0
        return True, float(image_pixels) / page_area
    except ValueError:
        raise
    except Exception:
        return False, 0.0


def _page_has_large_image(page, min_area_ratio: float = 0.30) -> bool:
    """Return True if a page embeds an image XObject covering >= min_area_ratio of page area."""
    try:
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        page_area = max(width * height, 1.0)
        _found, image_pixels = _inspect_resources_for_images(page.get("/Resources"))
        if not _found:
            return False
        # Typical scanned/schedule images have far more pixels than points, so also guard against
        # tiny logos (e.g. <= 200x200px) while flagging schedule-sized embedded images.
        return image_pixels >= max(250_000, int(page_area * min_area_ratio))
    except ValueError:
        raise
    except Exception:
        return False


def _has_structured_digital_door_card(text: str) -> bool:
    """Return True when extracted text clearly contains a structured digital door card (ID + rating + status)."""
    if not text or len(text.strip()) < 80:
        return False
    has_id = bool(re.search(r"(?im)\bdoor\s*(?:id|ref(?:erence)?|no\.?|number)\s*[:=]\s*[A-Z0-9]", text))
    has_rating = bool(re.search(r"(?im)\b(?:fire\s*)?rating\s*[:=]\s*(?:FD|EI)\s*(?:20|30|45|60|90|120|240)", text))
    has_status = bool(re.search(r"(?im)\b(?:status|outcome|result)\s*[:=]\s*(?:pass|fail|no\s+access|not\s+inspected|excluded)", text))
    has_pipe = bool(re.search(r"(?im)^\s*(?:DOOR|REF|ASSET)\s+[A-Z0-9/-]+\s*\|", text))
    return (has_id and has_rating and has_status) or (has_pipe and has_rating and has_status)


def _rendered_max_image_area_ratio(chunk_bytes: bytes, page_idx: int) -> float | None:
    """Return max rendered image area / page area ratio using pdfplumber layout geometry."""
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(chunk_bytes)) as pdf:
            p = pdf.pages[page_idx]
            page_area = max(float(p.width) * float(p.height), 1.0)
            return max(
                (
                    (float(img.get("width", 0)) * float(img.get("height", 0))) / page_area
                    for img in (p.images or [])
                ),
                default=0.0,
            )
    except Exception:
        return None


def smart_extract_text_and_density(chunk_bytes: bytes, start_page: int) -> tuple[str, bool]:
    """Blank divider pages are neutral; full-page scans and sparse mixed pages use Vision/OCR routing.

    P2-04 refinement: standard digital Bolster/RiskBase/FireDNA door-card pages that embed
    physical evidence photos (< 60% rendered page area) alongside structured digital door records
    (ID + rating + status) are treated as rich digital text rather than forcing OCR HOLD.
    """
    reader = PdfReader(io.BytesIO(chunk_bytes))
    if not reader.pages:
        return "", False
    pages_txt = []
    rich_pages = 0
    scanned_pages = 0
    mixed_pages = 0
    for idx, page in enumerate(reader.pages):
        txt = (page.extract_text() or "").strip()
        if len(txt) >= 30:
            if _page_has_large_image(page):
                rendered_ratio = _rendered_max_image_area_ratio(chunk_bytes, idx)
                if rendered_ratio is None:
                    _has_img, rendered_ratio = _page_image_area_ratio(page)
                if rendered_ratio < 0.60 and _has_structured_digital_door_card(txt):
                    rich_pages += 1
                else:
                    mixed_pages += 1
            else:
                rich_pages += 1
        elif _page_has_image_content(page):
            scanned_pages += 1
        if txt:
            pages_txt.append(f"--- PAGE {start_page + idx} ---\n{txt}")
    full_text = "\n\n".join(pages_txt)
    effective_pages = rich_pages + scanned_pages + mixed_pages
    ratio = rich_pages / max(1, effective_pages)
    sufficient = (
        mixed_pages == 0
        and (
            (len(full_text) >= 40 and scanned_pages == 0)
            or (len(full_text) >= 1200 and scanned_pages <= 2)
            or (len(full_text) >= 200 and ratio >= 0.60)
        )
    )
    return full_text, sufficient


def parse_email_rates_local(email_text: str, defaults: dict) -> tuple[dict, bool]:
    """Parse independent commercial fields from active email body only using exact Decimal math.

    Flags out-of-bounds values (>100% markup, >50% VAT, <£10/hr or >£500/hr, >2dp hourly rate,
    negative amounts), discounts/credits/rebates, and conflicting duplicate rate mentions in
    out['_anomalies'] and out['_commercial_flags'] instead of silently truncating or ignoring them.
    """
    from decimal import Decimal, InvalidOperation
    from app.engine.email_preprocessor import sanitize_email_text
    from app.engine.money import q2

    san = sanitize_email_text(email_text)
    txt = san["clean_text"].strip()
    out = dict(defaults)
    out.setdefault("site_fee_gbp", defaults.get("setup_fee_gbp"))
    out.setdefault("certification_fee_gbp", 0.0)
    detected: set[str] = set()
    anomalies: list[str] = []

    if san.get("stripped_disclaimer_has_rate_hint"):
        anomalies.append("EMAIL_RATE_HINT_IN_STRIPPED_DISCLAIMER")

    def _dec(raw: str) -> Decimal | None:
        try:
            d = Decimal(str(raw).replace(",", "").strip())
            return d if d.is_finite() else None
        except (InvalidOperation, ValueError):
            return None

    def assign_dec(name: str, values: list[Decimal], minimum: Decimal, maximum: Decimal, divisor: Decimal = Decimal("1"), *, check_2dp: bool = False):
        if not values:
            return
        scaled = [v / divisor for v in values]
        unique_vals = list(dict.fromkeys(scaled))
        if len(unique_vals) > 1:
            anomalies.append(f"CONFLICTING_{name.upper()}_IN_EMAIL: {[str(v) for v in unique_vals]}")
            detected.add(name)
            return
        val = unique_vals[0]
        if check_2dp and val != val.quantize(Decimal("0.01")):
            anomalies.append(f"SUB_PENNY_{name.upper()}_DETECTED: {val}")
            return
        if not (minimum <= val <= maximum):
            anomalies.append(f"OUT_OF_RANGE_{name.upper()}: {val}")
            return
        # Legacy suggestion payload is consumed as numeric values by main.py:2342; retain its float boundary.
        out[name] = float(q2(val, name))
        detected.add(name)

    if txt:
        # 1. Detect negative/discount/credit/rebate commercial instructions explicitly.
        if re.search(
            r"(?i)(?:-\s*£\s*\d|£\s*-\s*\d|\bless\s+£\s*\d|\bless\s+\d+(?:\.\d+)?\s*%|\b\d+(?:\.\d+)?\s*%\s*(?:trade\s+)?discount\b|\bdiscount\b|\brebate\b|\bcredit\s+note\b|\bgoodwill\b|\bdeduct\b)",
            txt,
        ):
            anomalies.append("EMAIL_DISCOUNT_OR_NEGATIVE_LINE_DETECTED")

        # 2. Hourly labour rate (requires explicit £ or /hr qualifier; preserves full precision for >2dp check).
        hr_vals: list[Decimal] = []
        for m in re.finditer(
            r"(?:£\s*(-?\d+(?:\.\d+)?)\s*(?:/\s*hr|/\s*hour|per\s+hour|p/h|ph)\b|"
            r"\b(?:hourly|joiner|labour|carpenter)\s*(?:rate)?\s*(?:is|[:=-])?\s*(?:£\s*(-?\d+(?:\.\d+)?)|(-?\d+(?:\.\d+)?)\s*(?:/\s*hr|/\s*hour|per\s+hour|p/h|ph)\b))",
            txt, flags=re.IGNORECASE,
        ):
            raw_num = m.group(1) or m.group(2) or m.group(3)
            d = _dec(raw_num)
            if d is not None:
                hr_vals.append(d)
        assign_dec("hourly_rate", hr_vals, Decimal("10"), Decimal("500"), check_2dp=True)

        # 3. Material markup (anchor prevents '100%' matching '00%' or '125%' matching '25%'!).
        mk_vals: list[Decimal] = []
        for m in re.finditer(
            r"(?:(?<![\d.])(-?\d{1,4}(?:\.\d+)?)\s*%\s*(?:material\s*)?markup\b|"
            r"\bmarkup\s*(?:is|[:=-])?\s*(?<![\d.])(-?\d{1,4}(?:\.\d+)?)\s*%)",
            txt, flags=re.IGNORECASE,
        ):
            raw_num = m.group(1) or m.group(2)
            d = _dec(raw_num)
            if d is not None:
                mk_vals.append(d)
        assign_dec("material_markup", mk_vals, Decimal("0"), Decimal("1"), Decimal("100"))

        # 4. Site / setup fee (supports both 'site fee £0' / 'site fee: 0' AND reversed '£0 site fee'!).
        sf_vals: list[Decimal] = []
        for m in re.finditer(
            r"(?:\b(?:site|setup|set-up|prelims?|admin)\s*(?:fee|charge|cost)\s*(?:is|[:=-])?\s*(?:£\s*(-?\d{1,6}(?:\.\d+)?)|(?<![\d.£-])(0)(?![\d.%]))|"
            r"£\s*(-?\d{1,6}(?:\.\d+)?)\s+(?:site|setup|set-up|prelims?|admin)\s*(?:fee|charge|cost)\b)",
            txt, flags=re.IGNORECASE,
        ):
            raw_num = m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3))
            d = _dec(raw_num)
            if d is not None:
                sf_vals.append(d)
        assign_dec("site_fee_gbp", sf_vals, Decimal("0"), Decimal("50000"))

        # 5. Certification fee.
        cert_vals: list[Decimal] = []
        cert_pattern = (
            r"(?:BM\s*TRADA|certification|certificate|Q[- ]?Mark)"
            r"[^\n£]{0,30}\b(?:fee|charge|cost)\b[^\n£]{0,20}£\s*(-?\d{1,6}(?:\.\d+)?)"
        )
        for m in re.finditer(cert_pattern, txt, flags=re.IGNORECASE):
            d = _dec(m.group(1))
            if d is not None and d != 0:
                cert_vals.append(d)
        cert_pattern_reverse = (
            r"£\s*(-?\d{1,6}(?:\.\d+)?)\s*(?:for\s+)?"
            r"(?:BM\s*TRADA|certification|certificate|Q[- ]?Mark)\s*(?:fee|charge|cost)"
        )
        for m in re.finditer(cert_pattern_reverse, txt, flags=re.IGNORECASE):
            d = _dec(m.group(1))
            if d is not None and d != 0:
                cert_vals.append(d)
        assign_dec("certification_fee_gbp", cert_vals, Decimal("0.01"), Decimal("50000"))

        # 6. VAT rate (anchor prevents '100% VAT' matching '00% VAT'!).
        vat_vals: list[Decimal] = []
        for m in re.finditer(
            r"(?:\bvat(?:\s+rate)?\s*(?:is|[:=-])?\s*(?<![\d.])(-?\d{1,4}(?:\.\d+)?)\s*%|"
            r"(?<![\d.])(-?\d{1,4}(?:\.\d+)?)\s*%\s*vat\b)",
            txt, flags=re.IGNORECASE,
        ):
            raw_num = m.group(1) or m.group(2)
            d = _dec(raw_num)
            if d is not None:
                vat_vals.append(d)
        assign_dec("vat_rate", vat_vals, Decimal("0"), Decimal("0.50"), Decimal("100"))

    sf = Decimal(str(out.get("site_fee_gbp") or 0))
    cf = Decimal(str(out.get("certification_fee_gbp") or 0))
    out["setup_fee_gbp"] = float(q2(sf + cf, "setup_fee_gbp"))
    out["_detected_fields"] = detected
    out["_anomalies"] = list(dict.fromkeys(anomalies))
    out["_commercial_flags"] = list(out["_anomalies"])
    rate_hint = bool(anomalies or re.search(
        r"[£%]|\b(?:rate|markup|fee|prelim|vat|discount|rebate|credit\s+note|BM\s*TRADA|certification|Q[- ]?Mark)\b",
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
    """Merge duplicate SKUs at max quantity; preserve malformed entries as UNMAPPED and avoid 600-min cap."""
    from decimal import Decimal, InvalidOperation
    from app.engine.money import line_total, q2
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
            old.append({"part_code": "UNMAPPED", "part_needed": "Malformed material entry", "qty": None, "is_unmapped": True})
            changed = added = True
            continue
        sku = signature(material)
        if not sku:
            entry = dict(material)
            entry["part_code"] = "UNMAPPED"
            entry["is_unmapped"] = True
            old.append(entry)
            changed = added = True
            continue
        raw_qty = material.get("qty")
        qty = None
        if raw_qty not in (None, "") and not isinstance(raw_qty, bool):
            try:
                parsed_q = Decimal(str(raw_qty))
                if parsed_q.is_finite() and parsed_q > 0 and parsed_q == parsed_q.to_integral_value():
                    qty = int(parsed_q)
            except (InvalidOperation, TypeError, ValueError):
                qty = None
        current = by_sku.get(sku)
        if current is None:
            current = dict(material)
            old.append(current)
            by_sku[sku] = current
            changed = added = True
            continue
        raw_cur = current.get("qty")
        current_qty = None
        if raw_cur not in (None, "") and not isinstance(raw_cur, bool):
            try:
                parsed_cur = Decimal(str(raw_cur))
                if parsed_cur.is_finite() and parsed_cur > 0 and parsed_cur == parsed_cur.to_integral_value():
                    current_qty = int(parsed_cur)
            except (InvalidOperation, TypeError, ValueError):
                current_qty = None
        if qty is not None and (current_qty is None or qty > current_qty):
            current["qty"] = qty
            try:
                rate = Decimal(str(current.get("unit_cost_gbp"))) if current.get("unit_cost_gbp") not in (None, "") else None
            except (InvalidOperation, TypeError, ValueError):
                rate = None
            # Legacy door payload remains numeric for main.py:3207 and downstream consumers.
            current["line_total_gbp"] = float(line_total(qty, rate)) if rate is not None else None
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
        f"{m.get('qty')}x {m.get('part_needed') or m.get('part_code') or 'UNMAPPED'}"
        if m.get("qty") is not None else str(m.get("part_needed") or m.get("part_code") or "UNMAPPED")
        for m in old if isinstance(m, dict)
    )
    has_missing_total = any(
        m.get("is_unmapped") or m.get("line_total_gbp") in (None, "")
        for m in old if isinstance(m, dict)
    )
    existing_door["total_parts_gbp"] = None if has_missing_total else float(
        q2(sum((Decimal(str(m["line_total_gbp"])) for m in old if isinstance(m, dict)), Decimal("0.00")), "total_parts_gbp")
    )
    existing_door["is_unmapped"] = any(bool(m.get("is_unmapped")) for m in old if isinstance(m, dict))
    if existing_door.get("has_est_time") and new_door.get("has_est_time"):
        try:
            old_mins = max(0, int(Decimal(str(existing_door.get("labour_mins") or 0))))
            new_mins = max(0, int(Decimal(str(new_door.get("labour_mins") or 0))))
        except (InvalidOperation, TypeError, ValueError):
            existing_door["has_est_time"] = False
            existing_door["labour_mins"] = None
        else:
            existing_door["labour_mins"] = (old_mins + new_mins) if added else max(old_mins, new_mins)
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

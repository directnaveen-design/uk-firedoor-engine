"""Adversarial chaos tests: 250-door scale/RSS memory guard, LLM census drop, zero-retention cleanup, and log PII scan."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import resource
import time
from pathlib import Path

import openpyxl
import pytest
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.colors import HexColor, black
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
from pypdf import PdfReader

import main
from app.engine.deterministic_parser import parse_xlsx_bytes
from generators import generate_client_tender_pack_pdf, generate_client_tender_schedule


def _make_250_door_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Door_Schedule"
    ws.append(["Door ID", "Location", "Fire Rating", "Status", "Defects", "Actions", "Surveyor Notes"])
    for i in range(1, 251):
        st = "Pass" if i % 5 == 0 else ("No Access" if i % 13 == 0 else "Fail")
        defects = "None" if st == "Pass" else ("Locked" if st == "No Access" else "Worn intumescent strip; closer weak")
        actions = "No remedial action recorded" if st != "Fail" else "Replace 3 lengths intumescent strip; fit 1x overhead closer"
        notes = f"Tenant John Smith 07700 {900000 + i} wheelchair check; EN 1634-1" if i % 20 == 0 else "Timber frame"
        ws.append([f"FD-{i:03d}", f"Floor {(i // 25) + 1} Corridor {i}", "FD30S", st, defects, actions, notes])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_250_door_scale_runtime_and_peak_rss_under_350mb(tmp_path):
    t0 = time.perf_counter()
    raw_xlsx = _make_250_door_xlsx()
    parsed = parse_xlsx_bytes(raw_xlsx)
    assert len(parsed["doors"]) == 250

    failed, passed, no_access, not_inspected, excluded, _qa = main.process_extracted_doors(parsed["doors"])
    records = failed + passed + no_access + not_inspected + excluded
    assert len(records) == 250
    for r in records:
        r.setdefault("door_uid", r["door_id"])

    b_info = {
        "job_id": "fd_scale250",
        "release_state": "QUOTE_BLOCKED",
        "hold_no_rate": True,
        "needs_review": True,
        "client_company": "Scale Council",
        "contractor_company": "Scale Contractor Ltd",
        "building_name": "Tower Block Estate, London, SE1 1AA",
        "jurisdiction": "England & Wales",
        "survey_date": "20 December 2026",
        "estimate_date": "29 Dec 2026",
        "survey_standard": "BS 8214:2026",
        "estimate_reference_standard": "BS 8214:2026",
        "all_status_records": records,
        "passed_count": len(passed),
        "no_access_count": len(no_access),
        "not_inspected_count": len(not_inspected),
        "excluded_count": len(excluded),
        "review_reasons": ["Scale stress test HOLD"],
    }
    xlsx_out = tmp_path / "Tower_Block_Estate_scale250_QS_REVIEW_SCHEDULE_v1.xlsx"
    pdf_out = tmp_path / "Tower_Block_Estate_scale250_QS_REVIEW_PACK_v1.pdf"
    generate_client_tender_schedule(b_info, str(xlsx_out))
    b_info["output_xlsx_sha256"] = hashlib.sha256(xlsx_out.read_bytes()).hexdigest()
    generate_client_tender_pack_pdf(b_info, str(pdf_out))
    elapsed = time.perf_counter() - t0
    peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    reader = PdfReader(str(pdf_out))
    assert len(reader.pages) >= 5
    full_text = " ".join(p.extract_text() or "" for p in reader.pages)
    assert "FD-001" in full_text and "FD-250" in full_text
    assert "John Smith" not in full_text
    assert "wheelchair" not in full_text.lower()
    assert peak_rss_mb <= 350.0, f"Peak RSS exceeded Railway 512MB safety ceiling: {peak_rss_mb:.1f} MB"
    # Expose metrics clearly in pytest -s / QA gate output
    print(f"[SCALE_250] elapsed={elapsed:.2f}s peak_rss_mb={peak_rss_mb:.1f} pages={len(reader.pages)}")


def test_simulated_llm_row_drop_triggers_hold_extraction_incomplete(monkeypatch):
    status_updates = []
    callbacks = []

    class _FakeHttp:
        def __init__(self, **_kw):
            self.deleted = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *_a, **_kw):
            class _S:
                status_code = 200
                headers = {"content-length": str(len(pdf_bytes))}

                def raise_for_status(self):
                    return None

                async def aiter_bytes(self, chunk_size=65536):
                    yield pdf_bytes

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            return _S()

        async def post(self, *_a, **_kw):
            class _P:
                status_code = 200

                def raise_for_status(self):
                    return None

                def json(self):
                    return {"signedURL": ""}

            return _P()

        async def delete(self, url, **_kw):
            self.deleted.append(url)
            class _D:
                status_code = 204
            return _D()

    # Build minimal 3-door digital PDF
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4))
    tbl = Table([
        ["Door ID", "Location", "Rating", "Status", "Findings", "Actions"],
        ["FD-01", "Lobby", "FD30S", "Fail", "Bad closer", "Fit 1x closer"],
        ["FD-02", "Corridor", "FD30S", "Fail", "Bad seal", "Fit 1x seal"],
        ["FD-03", "Stair", "FD60S", "Pass", "OK", "None"],
    ])
    tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, black), ("BACKGROUND", (0, 0), (-1, 0), HexColor("#EEEEEE"))]))
    doc.build([tbl])
    pdf_bytes = buf.getvalue()

    async def _claim(*_a):
        return True, False

    async def _update(_c, _j, payload):
        status_updates.append(dict(payload))

    async def _cb(_c, payload, **_kw):
        callbacks.append(dict(payload))
        return True, 200, "ok"

    async def _fake_parse(*_a, **_kw):
        # Simulate LLM dropping FD-02 (census=3 vs extracted=2!)
        return (
            {
                "census": {"independent_total": 3, "unique_ids": ["FD-01", "FD-02", "FD-03"]},
                "doors": [
                    {"door_id": "FD-01", "status": "fail", "rating": "FD30S", "findings": "Bad closer", "required_works": "Fit 1x closer", "materials": []},
                    {"door_id": "FD-03", "status": "pass", "rating": "FD60S", "findings": "OK", "required_works": "None", "materials": []},
                ],
                "_review_reasons": [],
            },
            "FakeLLM-DropSim",
        )

    class _Tracker:
        def __init__(self, *_a):
            pass
        async def update(self, *_a, **_kw): pass
        async def append_status(self, *_a, **_kw): pass
        async def publish_xray(self, *_a, **_kw): pass

    monkeypatch.setattr(main.httpx, "AsyncClient", _FakeHttp)
    monkeypatch.setattr(main, "claim_job_processing", _claim)
    monkeypatch.setattr(main, "update_job_status", _update)
    monkeypatch.setattr(main, "TelegramJobTracker", _Tracker)
    monkeypatch.setattr(main, "start_job_heartbeat", lambda *_a: None)
    async def _noop(*_a, **_kw): return None
    monkeypatch.setattr(main, "stop_job_heartbeat", _noop)
    monkeypatch.setattr(main, "PRODUCTION_AI_ENABLED", True)
    monkeypatch.setattr(main, "extract_chunk_with_gemini", _fake_parse)
    monkeypatch.setattr(main, "fetch_customer_rate_card", lambda *_a: _async_val(([], None)))
    monkeypatch.setattr(main, "fetch_customer_aliases_and_overrides", lambda *_a: _async_val(({}, {})))
    monkeypatch.setattr(main, "create_supabase_signed_preview_url", _noop)
    monkeypatch.setattr(main, "fetch_customer_credit_balance", lambda *_a: _async_val(5))
    monkeypatch.setattr(main, "deliver_success_callback", _cb)
    monkeypatch.setattr(main, "_schedule_ops_alert", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-secret")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "B5k-7Qm2Vt9Zr4Lw8Nc3Hd6Ps1Yj5Tg0Kx")

    job = main.ProcessJobRequest(
        job_id="fd_censusdrop",
        customer_id="00000000-0000-4000-8000-000000000001",
        source_format="pdf",
    )
    asyncio.run(main._execute_pipeline_core(job, {}))
    assert callbacks, f"Expected HOLD callback, updates={status_updates}"
    cb = callbacks[-1]
    assert cb["release_state"] != "READY"
    assert any("HOLD_EXTRACTION_INCOMPLETE" in r for r in cb.get("reasons", [])), (
        f"Expected HOLD_EXTRACTION_INCOMPLETE in reasons, got: {cb.get('reasons')}"
    )


async def _async_val(v):
    return v


def test_zero_retention_cleanup_and_log_pii_scan(caplog, monkeypatch):
    deleted_paths = []

    class _MockClient:
        async def delete(self, url, **_kw):
            deleted_paths.append(url)
            class _R:
                status_code = 204
            return _R()

    monkeypatch.setattr(main, "ZERO_RETENTION_PURGE", True)
    monkeypatch.setattr(main, "SUPABASE_URL", "https://sb.example.invalid")
    monkeypatch.setattr(main, "SUPABASE_SECRET_KEY", "test-secret-xyz")
    assert asyncio.run(main.purge_raw_survey_object(_MockClient(), "fd_cleanup1/survey.pdf")) is True
    assert deleted_paths == ["https://sb.example.invalid/storage/v1/object/raw-surveys/fd_cleanup1/survey.pdf"]

    # Confirm no residual firedoor_ temp dirs exist after pipeline runs
    import tempfile
    leftover = list(Path(tempfile.gettempdir()).glob("firedoor_*"))
    assert leftover == [], f"Residual temp dirs found: {leftover}"

    # Confirm safe_error_summary + redact_sensitive strip secrets, phones, emails, NINO, bank details, health notes
    with caplog.at_level(logging.INFO):
        msg = main.safe_error_summary(RuntimeError(
            "Failed for john.doe@corp.co.uk 07700 900123 NI AB123456C Sort 12-34-56 Acct 12345678 "
            "wheelchair user dementia Bearer supersecret123"
        ))
        logging.getLogger("fdest.test").error("%s", msg)
    combined = msg + " " + caplog.text
    for secret in ("john.doe@corp.co.uk", "07700 900123", "AB123456C", "12-34-56", "12345678", "wheelchair", "dementia", "supersecret123"):
        assert secret.lower() not in combined.lower(), f"Unredacted token in logs: {secret}"

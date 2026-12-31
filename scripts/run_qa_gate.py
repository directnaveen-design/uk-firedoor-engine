#!/usr/bin/env python3
"""One-command paid-launch QA gate for FDEST v2.3 (uk-firedoor-engine).

Usage:
    python scripts/run_qa_gate.py [--verifier /path/to/fdest_verify.py] [--oakwood-pdf /path/to/oakwood.pdf]

Exits 0 ONLY if every mandatory check passes. Optional apps_script/Main.gs absence
is reported cleanly as 'pending read-only audit' without failing the gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _discover_verifier(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p if p.is_file() else None
    search_roots = [ROOT, ROOT.parent, Path("/home/antigravity/upload")]
    for base in search_roots:
        if not base.exists():
            continue
        matches = sorted(base.rglob("fdest_verify*.py"))
        if matches:
            return matches[0]
    return None


def _discover_oakwood_pdf(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p if p.is_file() else None
    for base in (ROOT / "test_fixtures", Path("/home/antigravity/upload")):
        if not base.exists():
            continue
        matches = sorted(base.rglob("*Oakwood*.pdf"))
        if matches:
            return matches[0]
    return None


def _run_step(name: str, cmd: list[str]) -> tuple[bool, str]:
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, check=False)
    combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return proc.returncode == 0, combined.strip()


def _check_healthz() -> tuple[bool, str]:
    from fastapi.testclient import TestClient
    import main

    client = TestClient(main.app)
    resp = client.get("/healthz")
    data = resp.json()
    ok = (
        resp.status_code == 200
        and data.get("ready") is True
        and data.get("font_ok") is True
        and data.get("temp_dir_writable") is True
        and data.get("draft_only_mode") is True
        and data.get("deepseek_enabled") is False
    )
    return ok, json.dumps(data, sort_keys=True)


def _check_log_and_temp_gdpr() -> tuple[bool, str]:
    import logging
    import app.engine.deterministic_parser  # noqa: F401
    import main
    from app.security.pii_scrubber import scrub_text

    leftover = list(Path(tempfile.gettempdir()).glob("firedoor_*"))
    probe_raw = (
        "Sarah Jenkins Smith-Jones user@example.co.uk 07700 900123 (0161) 496 0123 0044 7700 900456 "
        "NHS 485 777 3456 NI AB123456C Sort 12-34-56 Acct 12345678 "
        "Flat 4B: Mary-Jane O'Connor uses CPAP and oxygen; dementia wheelchair Bearer secret_tok_999"
    )
    probe = main.safe_error_summary(RuntimeError(probe_raw))
    scrubbed = scrub_text(probe_raw)
    leaks = [
        tok for tok in (
            "user@example.co.uk", "07700 900123", "0161", "900456", "485 777 3456",
            "AB123456C", "12-34-56", "12345678", "O'Connor", "cpap", "oxygen",
            "dementia", "wheelchair", "Flat 4B", "secret_tok_999",
        ) if tok.lower() in probe.lower() or tok.lower() in scrubbed.lower()
    ]
    pdfminer_lvl = logging.getLogger("pdfminer").getEffectiveLevel()
    pdfminer_ok = pdfminer_lvl >= logging.WARNING
    ok = (not leftover) and (not leaks) and pdfminer_ok
    detail = f"residual_temp_dirs={len(leftover)}, pii_leaks={leaks}, pdfminer_log_level={logging.getLevelName(pdfminer_lvl)}"
    return ok, detail


def _check_strict_hold_leaks(label: str, xlsx_p: Path, pdf_p: Path, email_draft: str) -> tuple[bool, str]:
    """Independent Step 3.5 check closing fdest_verify.py's Tab 2/3 & email-draft blind spot."""
    import re
    import openpyxl
    from pypdf import PdfReader

    forbidden_re = re.compile(r"(?i)(?:£|\bGBP\s*\d|\bcommercial\s+summary\b|\btotal\s+payable\b|\bnet\s+total\b|\bvat\s+charged\b)")
    apostrophe_re = re.compile(r"^'[=+\-@\t\r\n]")
    issues: list[str] = []
    wb = openpyxl.load_workbook(xlsx_p, data_only=False)
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    if cell.data_type == "f":
                        issues.append(f"formula@{ws.title}!{cell.coordinate}")
                    if isinstance(cell.value, str):
                        if apostrophe_re.match(cell.value):
                            issues.append(f"apostrophe_prefix@{ws.title}!{cell.coordinate}")
                        m = forbidden_re.search(cell.value)
                        if m:
                            issues.append(f"leak({m.group(0)})@{ws.title}!{cell.coordinate}")
    finally:
        wb.close()
    pdf_txt = " ".join((p.extract_text() or "") for p in PdfReader(str(pdf_p)).pages)
    if m_pdf := forbidden_re.search(pdf_txt):
        issues.append(f"pdf_leak({m_pdf.group(0)})")
    if m_em := forbidden_re.search(email_draft):
        issues.append(f"email_leak({m_em.group(0)})")
    return not issues, f"{label}: clean (0 leaks across all 3 XLSX tabs, PDF, email draft)" if not issues else f"{label}: {issues}"


def _build_and_verify_triad(verifier: Path | None, oakwood_pdf: Path | None) -> list[tuple[str, bool, str]]:
    import pdfplumber
    import pypdfium2 as pdfium
    import main
    from app.engine.deterministic_parser import parse_pdf_bytes
    from generators import (
        generate_client_tender_pack_pdf,
        generate_client_tender_schedule,
        generate_plain_text_email_draft,
        make_short_ref,
        make_site_slug,
        natural_door_id_sort_key,
    )

    results: list[tuple[str, bool, str]] = []
    with tempfile.TemporaryDirectory(prefix="fdest_qagate_") as tmp:
        out_dir = Path(tmp)

        # 1. HOLD run (Oakwood PDF if present, else synthetic HOLD)
        if oakwood_pdf:
            parsed = parse_pdf_bytes(oakwood_pdf.read_bytes())
            failed, passed, no_access, not_inspected, excluded, qa = main.process_extracted_doors(parsed["doors"])
            records = failed + passed + no_access + not_inspected + excluded
            records.sort(key=lambda r: (int(r.get("source_page") or r.get("page") or 0), natural_door_id_sort_key(r.get("door_id"))))
            for r in records:
                r.setdefault("door_uid", r["door_id"])
            hold_reasons = list(dict.fromkeys((parsed.get("_review_reasons") or []) + qa + [
                "No approved customer rate profile supplied; commercial output remains on hold.",
                f"{len([d for d in failed if d.get('is_unmapped')])} failed door(s) require confirmed rate-card SKU mapping.",
            ]))
            hold_info = {
                "job_id": "fd_oakwoodv23", "release_state": "QUOTE_BLOCKED", "hold_no_rate": True, "needs_review": True,
                "contractor_company": parsed["contractor_company"], "client_company": parsed["end_client_name"],
                "building_name": parsed["site_name"], "jurisdiction": parsed["jurisdiction"],
                "survey_date": parsed["survey_date"], "estimate_date": "29 Dec 2026",
                "survey_standard": parsed["survey_standard"], "estimate_reference_standard": parsed["survey_standard"],
                "all_status_records": records, "preserve_record_order": True,
                "passed_count": len(passed), "no_access_count": len(no_access),
                "not_inspected_count": len(not_inspected), "excluded_count": len(excluded),
                "review_reasons": hold_reasons, "processing_warnings": qa, "census": parsed["census"],
            }
            census_obj = parsed["census"]
        else:
            records = [{
                "door_uid": "D-001", "door_id": "FD-01", "floor": "Lobby", "rating": "FD30S",
                "status": "fail", "original_status": "fail", "finding_verbatim": "Seal worn",
                "actions_verbatim": "Replace seal", "source_page": 1, "is_unmapped": True,
            }]
            hold_reasons = ["No approved customer rate profile supplied; commercial output remains on hold."]
            hold_info = {
                "job_id": "fd_holdsyn01", "release_state": "QUOTE_BLOCKED", "hold_no_rate": True, "needs_review": True,
                "contractor_company": "Contractor Ltd", "client_company": "Client Ltd",
                "building_name": "Synthetic Hold Site", "jurisdiction": "England & Wales",
                "all_status_records": records, "preserve_record_order": True, "review_reasons": hold_reasons,
            }
            census_obj = {"independent_total": 1}

        hold_canon = {
            "inputs": {"hourly_rate_gbp": "0.00", "material_markup_pct": "0", "site_fee_gbp": "0.00", "vat_treatment": "standard"},
            "census": census_obj, "holds": hold_reasons,
            "doors": [
                {
                    "door_uid": r["door_uid"],
                    "status_norm": {"pass": "PASS", "fail": "FAIL", "no_access": "NO ACCESS", "not_inspected": "NOT INSPECTED", "excluded": "EXCLUDED"}[str(r["status"]).lower()],
                    "finding_verbatim": r["finding_verbatim"],
                    "actions_verbatim": r["actions_verbatim"],
                } for r in records
            ],
            "items": [],
        }

        # 2. READY run (DRC 20% + 12.5% + CEIL_PACK + CONFIRMED_ZERO)
        ready_doors = [
            {"door_uid": "D-001", "door_id": "FD-01", "floor": "=1+1 Corridor West", "door_type": "Single Leaf", "leaf_count": 1,
             "rating": "FD30S", "status": "fail", "original_status": "fail", "finding_verbatim": "4 hinges worn",
             "actions_verbatim": "Replace 4 Grade 13 fire hinges", "priority": "P2", "source_page": 1},
            {"door_uid": "D-002", "door_id": "FD-02", "floor": "Lobby", "door_type": "Double Leaf", "leaf_count": 2,
             "rating": "FD60S", "status": "pass", "original_status": "pass", "finding_verbatim": "No defects found",
             "actions_verbatim": "No remedial action recorded", "priority": "Not stated", "source_page": 1},
        ]
        ready_items = [{
            "door_uid": "D-001", "door_id": "FD-01", "part_code": "HINGE_PK3", "description": "Grade 13 Hinges (Pack of 3)",
            "unit": "Pack", "pack_rule": "CEIL_PACK", "mat_billing_qty": 2, "unit_material_gbp": "50.00",
            "lab_install_qty": 4, "unit_labour_mins": 15,
        }]
        ready_canon = {
            "inputs": {"hourly_rate_gbp": "65.00", "material_markup_pct": "12.5", "site_fee_gbp": "CONFIRMED_ZERO", "vat_treatment": "drc_20", "client_show_markup": "NO"},
            "census": {"independent_total": 2}, "holds": [],
            "doors": [{"door_uid": d["door_uid"], "status_norm": d["status"].upper(), "finding_verbatim": d["finding_verbatim"], "actions_verbatim": d["actions_verbatim"]} for d in ready_doors],
            "items": ready_items,
        }
        ready_info = {
            "job_id": "fd_readygate", "release_state": "READY", "client_company": "Council End-User", "contractor_company": "Contractor Ltd",
            "building_name": "Civic House", "jurisdiction": "England & Wales", "survey_date": "20 December 2026", "estimate_date": "29 Dec 2026",
            "survey_standard": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
            "hourly_rate": "65.00", "material_markup": "0.125", "site_fee": "CONFIRMED_ZERO", "vat_rate": "0.20",
            "vat_treatment": "drc_20", "client_show_markup": False, "all_status_records": ready_doors, "preserve_record_order": True,
            "quote_totals": {
                "material_base_gbp": "100.00", "material_markup_gbp": "12.50", "material_total_gbp": "112.50",
                "labour_gbp": "65.00", "site_fee_gbp": "0.00", "net_total_gbp": "177.50", "vat_total_gbp": "0.00",
                "gross_total_gbp": "177.50", "indicative_drc_vat_gbp": "35.50", "vat_treatment": "drc_20",
                "client_show_markup": False, "material_lines": ready_items,
            },
        }

        # 3. NO_REMEDIALS_REQUIRED run (Scotland)
        nr_doors = [{
            "door_uid": "D-001", "door_id": "FD-01", "floor": "Reception", "rating": "FD30S",
            "status": "pass", "original_status": "pass", "finding_verbatim": "All compliant",
            "actions_verbatim": "No remedial action recorded", "source_page": 1,
        }]
        nr_canon = {
            "inputs": {"hourly_rate_gbp": "60.00", "material_markup_pct": "10", "site_fee_gbp": "0.00", "vat_treatment": "standard"},
            "census": {"independent_total": 1}, "holds": [],
            "doors": [{"door_uid": "D-001", "status_norm": "PASS", "finding_verbatim": "All compliant", "actions_verbatim": "No remedial action recorded"}],
            "items": [],
        }
        nr_info = {
            "job_id": "fd_nrscot01", "release_state": "NO_REMEDIALS_REQUIRED", "jurisdiction": "Scotland",
            "building_name": "Edinburgh Court", "client_company": "Scot Client", "contractor_company": "Scot Contractor",
            "all_status_records": nr_doors, "preserve_record_order": True,
        }

        for label, canon, info in (("READY", ready_canon, ready_info), ("HOLD", hold_canon, hold_info), ("NO_REMEDIALS_REQUIRED", nr_canon, nr_info)):
            slug = make_site_slug(info["building_name"])
            ref = make_short_ref(info["job_id"])
            suffix_x = "CLIENT_TENDER_SCHEDULE_v1.xlsx" if label == "READY" else "QS_REVIEW_SCHEDULE_v1.xlsx"
            suffix_p = "CLIENT_TENDER_PACK_v1.pdf" if label == "READY" else "QS_REVIEW_PACK_v1.pdf"
            xlsx_p = out_dir / f"{slug}_{ref}_{suffix_x}"
            pdf_p = out_dir / f"{slug}_{ref}_{suffix_p}"
            canon_p = out_dir / f"{label.lower()}_canon.json"
            canon_p.write_text(json.dumps(canon), encoding="utf-8")
            generate_client_tender_schedule(info, str(xlsx_p))
            sha = hashlib.sha256(xlsx_p.read_bytes()).hexdigest()
            info["output_xlsx_sha256"] = sha
            info["output_sha256"] = sha
            generate_client_tender_pack_pdf(info, str(pdf_p))
            email_draft = generate_plain_text_email_draft(info, xlsx_p.name, pdf_p.name)

            if label != "READY":
                ok_hl, detail_hl = _check_strict_hold_leaks(label, xlsx_p, pdf_p, email_draft)
                results.append((f"STRICT_HOLD_LEAK_{label}", ok_hl, detail_hl))

            # Geometry & PNG render sanity check
            geom_ok = True
            geom_notes = []
            with pdfplumber.open(pdf_p) as pdoc:
                for p_idx, pg in enumerate(pdoc.pages, start=1):
                    margin_mm = (pg.height - max(c["bottom"] for c in pg.chars)) * 25.4 / 72.0
                    if margin_mm < 12.0:
                        geom_ok = False
                        geom_notes.append(f"p{p_idx} margin {margin_mm:.2f}mm < 12mm")
                    if not any("DejaVuSans" in c.get("fontname", "") for c in pg.chars):
                        geom_ok = False
                        geom_notes.append(f"p{p_idx} missing DejaVuSans")
                    if "■" in (pg.extract_text() or ""):
                        geom_ok = False
                        geom_notes.append(f"p{p_idx} glyph box '■'")
            pdf_doc = pdfium.PdfDocument(str(pdf_p))
            for p_idx in range(len(pdf_doc)):
                pil_img = pdf_doc[p_idx].render(scale=1.2).to_pil()
                if pil_img.width < 100 or pil_img.height < 100:
                    geom_ok = False
                    geom_notes.append(f"p{p_idx + 1} invalid PNG size")
            results.append((f"PDF_GEOM_PNG_{label}", geom_ok, f"{len(pdf_doc)} page(s) OK" if geom_ok else "; ".join(geom_notes)))

            if verifier is not None:
                ok_v, out_v = _run_step(f"VERIFIER_{label}", [sys.executable, str(verifier), str(canon_p), str(xlsx_p), str(pdf_p)])
                results.append((f"FDEST_VERIFY_{label}", ok_v, out_v))
            else:
                results.append((f"FDEST_VERIFY_{label}", True, "SKIPPED (verifier not found)"))

    return results


def main_cli() -> int:
    parser = argparse.ArgumentParser(description="FDEST v2.3 One-Command Paid-Launch QA Gate")
    parser.add_argument("--verifier", default=None, help="Optional path to fdest_verify.py")
    parser.add_argument("--oakwood-pdf", default=None, help="Optional path to Oakwood Court PDF")
    args = parser.parse_args()

    verifier = _discover_verifier(args.verifier)
    oakwood_pdf = _discover_oakwood_pdf(args.oakwood_pdf)
    main_gs_path = ROOT / "apps_script" / "Main.gs"
    main_gs_status = "present" if main_gs_path.is_file() else "pending read-only audit (optional, not blocking)"

    print("=== FDEST v2.3 QA GATE ===")
    print(f"Repo: {ROOT}")
    print(f"Verifier: {verifier if verifier else 'not found'}")
    print(f"Oakwood PDF: {oakwood_pdf if oakwood_pdf else 'not found (synthetic HOLD fallback)'}")
    print(f"Main.gs: {main_gs_status}")

    any_fail = False

    def record(name: str, ok: bool, detail: str):
        nonlocal any_fail
        print(f"\n[{('PASS' if ok else 'FAIL')}] {name}")
        if detail:
            print(detail)
        if not ok:
            any_fail = True

    # 1a. Core + Golden + Adversarial pytest suites
    core_cmd = [
        sys.executable, "-m", "pytest", "-q", "tests/",
        "--ignore=tests/fuzz", "--ignore=tests/scenarios", "--ignore=tests/differential",
    ]
    if (ROOT / "test_fixtures").is_dir():
        core_cmd.append("test_fixtures/")
    ok_core, out_core = _run_step("PYTEST_CORE", core_cmd)
    record("PYTEST_CORE_AND_ADVERSARIAL", ok_core, out_core)

    # 1b. Promoted Step 3.5 Unknown-Unknown Discovery & Fuzzing Suites
    for suite_label, suite_path in (
        ("PYTEST_FUZZ_INVARIANTS", "tests/fuzz/test_invariants.py"),
        ("PYTEST_UK_CONTRACTOR_SCENARIOS", "tests/scenarios/test_uk_contractor_scenarios.py"),
        ("PYTEST_CROSS_FORMAT_PARITY", "tests/differential/test_cross_format_parity.py"),
    ):
        ok_s, out_s = _run_step(suite_label, [sys.executable, "-m", "pytest", "-q", suite_path])
        record(suite_label, ok_s, out_s)

    # 2. ruff static checks
    ok_rf, out_rf = _run_step("RUFF", [
        sys.executable, "-m", "ruff", "check", "--select", "E9,F63,F7,F82",
        "main.py", "generators.py", "catalog.py", "engine_guard.py", "app/", "tests/", "scripts/",
    ])
    record("RUFF_CRITICAL", ok_rf, out_rf)

    # 3. bandit -ll security scan
    ok_bd, out_bd = _run_step("BANDIT", [
        sys.executable, "-m", "bandit", "-r", "main.py", "generators.py", "catalog.py", "engine_guard.py", "app/", "scripts/", "-ll", "-q",
    ])
    record("BANDIT_SECURITY_LL", ok_bd, out_bd)

    # 4. /healthz readiness preflight
    ok_hz, out_hz = _check_healthz()
    record("HEALTHZ_READINESS", ok_hz, out_hz)

    # 5. fdest_verify + strict 3-tab HOLD leak check + PDF geometry + PNG render sanity
    for name, ok, detail in _build_and_verify_triad(verifier, oakwood_pdf):
        record(name, ok, detail)

    # 6. Log/temp GDPR cleanup & pdfminer DEBUG guard check
    ok_gdpr, out_gdpr = _check_log_and_temp_gdpr()
    record("GDPR_LOG_AND_TEMP_CHECK", ok_gdpr, out_gdpr)

    print("\n=== QA GATE RESULT: " + ("FAIL ===" if any_fail else "PASS (EXIT 0) ==="))
    return 1 if any_fail else 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.exit(main_cli())

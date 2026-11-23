import os
import py_compile
import openpyxl

import catalog
import generators
import main


def _sample_info():
    return {
        "building_name": "Maida Vale Mansion Block B",
        "client_company": "Westminster Estates",
        "contractor_company": "Apex Fire Doors Ltd",
        "standard_version": "BS 8214:2026",
        "survey_date": "18 Nov 2026",
        "hourly_rate": 60.0,
        "material_markup": 0.20,
        "vat_rate": 0.20,
        "site_fee": 295.0,
        "total_doors_surveyed": 6,
        "passed_count": 1,
        "passed_ids": ["D-01"],
        "no_access_count": 1,
        "no_access_ids": ["D-02"],
        "excluded_count": 1,
        "excluded_doors": [{"door_id": "D-03", "rating": "FD60", "reason": "Suspect ACM panel"}],
    }


def _sample_doors():
    return [
        {
            "door_id": "D-10",
            "floor": "Ground",
            "rating": "FD30S",
            "defect": '=HYPERLINK("http://evil","Click")\nGap 6mm',
            "remedial_action": "-Adjust hinges and fit drop seal",
            "priority": "High (P1)",
            "labour_mins": 40,
            "source_page": 1,
            "materials": [
                {"part_needed": "Drop Seal 915mm", "unit": "Each", "qty": 1, "unit_cost_gbp": 48.0, "is_unmapped": False}
            ],
        },
        {
            "door_id": "D-10",
            "floor": "First",
            "rating": "FD30S",
            "defect": "@SUM(1,2) Missing acoustic seal",
            "remedial_action": "Fit bespoke acoustic seal",
            "priority": "Medium (P2)",
            "labour_mins": 50,
            "source_page": 2,
            "materials": [
                {"part_needed": "UNMAPPED: Acoustic Drop Seal 1200mm", "unit": "Each", "qty": 2, "unit_cost_gbp": 0.0, "is_unmapped": True}
            ],
        },
        {
            "door_id": "D*1?",
            "floor": "Second",
            "rating": "FD60S",
            "defect": "+cmd|' /C calc'!A0 Broken glazing bead",
            "remedial_action": "Replace bespoke glazing cassette",
            "priority": "Critical (P0)",
            "labour_mins": 40,
            "source_page": 3,
            "materials": [
                {"part_needed": "UNMAPPED: Pyroguard Glazing Cassette", "unit": "Each", "qty": 1, "unit_cost_gbp": 0.0, "is_unmapped": True}
            ],
        },
    ]


def test_python_files_compile():
    for fname in ("catalog.py", "main.py", "generators.py"):
        if os.path.exists(fname):
            py_compile.compile(fname, doraise=True)


def test_catalog_prices_non_negative():
    for code, item in catalog.PARTS_CATALOG.items():
        if code == "NO_PARTS_REQ":
            assert float(item["unit_price_gbp"]) == 0.0
        else:
            assert float(item["unit_price_gbp"]) > 0, f"Invalid price for {code}"


def test_safety_hold_and_status_precedence():
    raw = [
        # Asbestos/ACM hold marked as 'pass' MUST be excluded, never passed
        {"door_id": "D-01", "floor": "G", "rating": "FD60", "status": "pass", "findings": "Suspect ACM panel", "required_works": "Specialist survey"},
        # Quarantine MUST be excluded, never no_access
        {"door_id": "D-02", "floor": "G", "rating": "FD30S", "status": "no_access", "findings": "Quarantine room hold", "required_works": "Hold"},
        # 'not_pass' MUST be fail, never pass
        {"door_id": "D-03", "floor": "1", "rating": "FD30S", "status": "not_pass", "findings": "Missing drop seal", "required_works": "Fit 915mm drop seal", "client_supplied": "false", "est_time_minutes": 45, "materials": [{"part_code": "DROP_SEAL_915", "qty": 1}]},
        # BER door with loose parts MUST keep only doorset
        {"door_id": "D-04", "floor": "1", "rating": "FD60S", "status": "fail", "findings": "BER", "required_works": "Full FD60S doorset", "priority_text": "CRITICAL - P1", "est_time_minutes": 240, "materials": [{"part_code": "DOORSET_FD60S_SGL", "qty": 1}, {"part_code": "HINGE_PAD_1MM", "qty": 6}]},
        # Fractional qty MUST be flagged
        {"door_id": "D-05", "floor": "2", "rating": "FD30", "status": "fail", "findings": "Missing strip", "required_works": "Fit strip", "est_time_minutes": 30, "materials": [{"part_code": "INTUM_STRIP_15X4_2100", "qty": 5.2}]},
    ]
    failed, passed, no_access, excluded, warnings = main.process_extracted_doors(raw)
    assert len(passed) == 0
    assert len(no_access) == 0
    assert {e["door_id"] for e in excluded} == {"D-01", "D-02"}
    assert len(failed) == 3
    d3 = next(d for d in failed if d["door_id"] == "D-03")
    assert d3["total_parts_gbp"] == 48.0  # client_supplied="false" did not drop parts!
    d4 = next(d for d in failed if d["door_id"] == "D-04")
    assert len(d4["materials"]) == 1 and d4["materials"][0]["part_code"] == "DOORSET_FD60S_SGL"
    assert d4["priority"] == "Critical (P1)"
    assert any("D-05" in w for w in warnings)


def test_group_split_and_parse_json():
    assert main.split_grouped_door_id("CCH-02-05 to CCH-02-07") == ["CCH-02-05", "CCH-02-06", "CCH-02-07"]
    assert main.split_grouped_door_id("MVM-04-11/A & B") == ["MVM-04-11/A", "MVM-04-11/B"]
    assert main.split_grouped_door_id("A-01 to B-03") == ["A-01 to B-03"]  # Cross-prefix guard
    parsed = main.parse_llm_json("&lt;think&gt;reasoning&lt;/think&gt;{\"ok\": true}")
    assert parsed["ok"] is True


def test_job_id_and_rate_validation():
    req = main.ProcessJobRequest(job_id="fd_abc12345", hourly_rate=60.0, material_markup=0.15, vat_rate=0.20, site_fee=295.0)
    assert req.job_id == "fd_abc12345"
    for bad_id in ("../etc/passwd", "fd_1", "bad_prefix_123456"):
        try:
            main.ProcessJobRequest(job_id=bad_id)
            raise AssertionError(f"Expected ValidationError for {bad_id}")
        except Exception:
            pass


def test_excel_5_tabs_and_financial_integrity(tmp_path):
    xlsx = tmp_path / "pack.xlsx"
    generators.generate_excel_pack(_sample_info(), _sample_doors(), str(xlsx))
    wb = openpyxl.load_workbook(str(xlsx), data_only=False)

    assert wb.sheetnames == [
        "Executive_Dashboard",
        "Carpenter_Schedule",
        "Material_Order_BoM",
        "1Click_Quote_Calculator",
        "Material_Breakdown",
    ]

    ws_c = wb["Carpenter_Schedule"]
    ws_b = wb["Material_Order_BoM"]
    ws_q = wb["1Click_Quote_Calculator"]

    assert str(ws_c["D5"].value).startswith("'=HYPERLINK")
    assert str(ws_c["E5"].value).startswith("'-Adjust")
    assert str(ws_c["D6"].value).startswith("'@SUM")
    assert str(ws_c["D7"].value).startswith("'+cmd")
    assert ws_c["M5"].value == "R001"
    assert "SUMPRODUCT" in str(ws_c["I5"].value)

    bom_names = [ws_b.cell(r, 1).value for r in range(5, 8)]
    assert any("UNMAPPED [D-10]: Acoustic Drop Seal 1200mm" in str(n) for n in bom_names)
    assert any("UNMAPPED [D*1?]: Pyroguard Glazing Cassette" in str(n) for n in bom_names)

    assert "Material_Breakdown!F5:" in str(ws_q["C11"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C14"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C15"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C16"].value)


def test_pdf_generates_valid_file(tmp_path):
    pdf = tmp_path / "report.pdf"
    generators.generate_prework_pdf(_sample_info(), _sample_doors(), str(pdf))
    assert pdf.exists()
    data = pdf.read_bytes()
    assert data.startswith(b"%PDF-")
    assert len(data) > 2000

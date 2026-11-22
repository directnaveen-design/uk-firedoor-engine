import os
import py_compile
import openpyxl

import catalog
import generators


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


def test_catalog_prices_positive():
    sku_dict = getattr(catalog, "UK_TRADE_CATALOG", None) or getattr(catalog, "MATERIAL_CATALOG", None)
    if isinstance(sku_dict, dict):
        for code, item in sku_dict.items():
            if isinstance(item, dict) and "unit_cost_gbp" in item:
                assert float(item["unit_cost_gbp"]) > 0, f"Invalid price for {code}"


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

    # Formula injection neutralized
    assert str(ws_c["D5"].value).startswith("'=HYPERLINK")
    assert str(ws_c["E5"].value).startswith("'-Adjust")
    assert str(ws_c["D6"].value).startswith("'@SUM")
    assert str(ws_c["D7"].value).startswith("'+cmd")

    # Unique Row Ref linking & exact-match SUMPRODUCT
    assert ws_c["M5"].value == "R001"
    assert ws_c["M6"].value == "R002"
    assert "SUMPRODUCT" in str(ws_c["I5"].value)

    # Distinct unmapped items in BoM (no collapsing into 1 row)
    bom_names = [ws_b.cell(r, 1).value for r in range(5, 8)]
    assert any("UNMAPPED [D-10]: Acoustic Drop Seal 1200mm" in str(n) for n in bom_names)
    assert any("UNMAPPED [D*1?]: Pyroguard Glazing Cassette" in str(n) for n in bom_names)

    # Quote driven directly from Material_Breakdown!F and blocks C14/C15/C16
    assert "Material_Breakdown!F5:" in str(ws_q["C11"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C14"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C15"].value)
    assert "QUOTE BLOCKED" in str(ws_q["C16"].value)


def test_excel_supports_over_500_doors(tmp_path):
    big_doors = [
        {
            "door_id": f"D-{i:04d}",
            "floor": "F1",
            "rating": "FD30",
            "defect": "Gap",
            "remedial_action": "Fit strip",
            "priority": "Low (P3)",
            "labour_mins": 30,
            "materials": [{"part_needed": "Intumescent Strip 15x4", "unit": "Length", "qty": 1, "unit_cost_gbp": 10.0, "is_unmapped": False}],
        }
        for i in range(1, 521)
    ]
    xlsx = tmp_path / "big.xlsx"
    generators.generate_excel_pack(_sample_info(), big_doors, str(xlsx))
    wb = openpyxl.load_workbook(str(xlsx), data_only=False)
    formula = str(wb["1Click_Quote_Calculator"]["C11"].value)
    assert "F575" in formula or "F57" in formula


def test_pdf_generates_valid_file(tmp_path):
    pdf = tmp_path / "report.pdf"
    generators.generate_prework_pdf(_sample_info(), _sample_doors(), str(pdf))
    assert pdf.exists()
    data = pdf.read_bytes()
    assert data.startswith(b"%PDF-")
    assert len(data) > 2000

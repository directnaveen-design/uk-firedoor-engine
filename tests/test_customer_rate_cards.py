from decimal import Decimal

import openpyxl
from pypdf import PdfReader

import main
from app.engine.deterministic_parser import _normalise_pdf_cell
from generators import generate_excel_pack, generate_prework_pdf, _QRFooterCanvas


CUSTOMER_A = "00000000-0000-4000-8000-00000000000a"
CUSTOMER_B = "00000000-0000-4000-8000-00000000000b"


def _row(customer_id=CUSTOMER_A, sku="HINGE_GRADE13_EACH", rate="7.25", minutes=15):
    return {"customer_id": customer_id, "canonical_sku": sku,
            "match_aliases": ["hinge grade 13", "grade 13 hinge"],
            "description": "Customer-confirmed Grade 13 hinge", "unit": "Each",
            "unit_material_rate_gbp": rate, "labour_minutes": minutes,
            "active": True, "confirmed_at": "2026-12-26T10:00:00Z"}


def _door(door_id="A-01", sku="HINGE_GRADE13_EACH", qty=2):
    return {"door_id": door_id, "labour_mins": None, "has_est_time": False,
            "labour_manual_review": False, "is_unmapped": True,
            "materials": [{"part_code": sku, "part_needed": "Grade 13 hinge",
                           "custom_description": None, "qty": qty, "unit": "Each",
                           "unit_cost_gbp": None, "line_total_gbp": None, "is_unmapped": True}]}


def test_customer_a_confirmed_rate_card_prices_and_penny_reconciles_excel_pdf(tmp_path):
    doors = [_door()]
    assert main.apply_customer_rate_cards(doors, [_row()], CUSTOMER_A)["ready"] is True
    quote = main.calculate_quote({"rates": {"labour_rate_gbp": "60.00", "material_markup": "0.15", "vat_rate": "0.20"}, "doors": doors})
    assert quote["status"] == "REQUOTE_READY"
    assert Decimal(quote["net_total_gbp"]) + Decimal(quote["vat_total_gbp"]) == Decimal(quote["gross_total_gbp"])
    info = {"job_id": "fd_customer_a", "client_company": "Customer A", "contractor_company": "Customer A",
            "building_name": "Rate Card Test", "survey_date": "2026-12-26", "survey_standard": "BS 8214:2026",
            "standard_version": "BS 8214:2026", "estimate_reference_standard": "BS 8214:2026",
            "hourly_rate": 60.0, "material_markup": 0.15, "vat_rate": 0.20, "site_fee": None,
            "vat_treatment": "VAT", "needs_review": False, "quote_totals": quote}
    xlsx, pdf = tmp_path / "customer-a.xlsx", tmp_path / "customer-a.pdf"
    generate_excel_pack(info, doors, str(xlsx))
    generate_prework_pdf(info, doors, str(pdf))
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    assert wb["Material_Breakdown"]["F5"].data_type == "f"
    assert "ROUND(D5*E5, 2)" in wb["Material_Breakdown"]["F5"].value
    assert wb["1Click_Quote_Calculator"]["C16"].data_type == "f"
    wb.close()
    pdf_text = " ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages)
    assert f"Net: £{Decimal(quote['net_total_gbp']):,.2f}" in pdf_text
    assert f"VAT: £{Decimal(quote['vat_total_gbp']):,.2f}" in pdf_text
    assert f"Gross: £{Decimal(quote['gross_total_gbp']):,.2f}" in pdf_text


def test_customer_b_never_inherits_customer_a_rate_and_missing_item_holds():
    doors = [_door()]
    result = main.apply_customer_rate_cards(doors, [_row(customer_id=CUSTOMER_A)], CUSTOMER_B)
    assert result["release_state"] == "QUOTE_BLOCKED"
    assert doors[0]["materials"][0]["unit_cost_gbp"] is None
    assert doors[0]["labour_mins"] is None
    partial = [_door(), _door("A-02", "DROP_SEAL_915")]
    result = main.apply_customer_rate_cards(partial, [_row()], CUSTOMER_A)
    assert result["release_state"] == "QUOTE_BLOCKED"
    assert partial[0]["materials"][0]["is_unmapped"] is False
    assert partial[1]["materials"][0]["is_unmapped"] is True


def test_unconfirmed_inactive_and_ambiguous_rows_fail_closed():
    inactive, unconfirmed = _row(), _row()
    inactive["active"], unconfirmed["confirmed_at"] = False, None
    ambiguous = _row(sku="OTHER_SKU")
    ambiguous["match_aliases"] = ["hinge grade 13", "grade 13 hinge"]
    doors = [_door(sku="UNMAPPED")]
    result = main.apply_customer_rate_cards(doors, [inactive, unconfirmed, _row(), ambiguous], CUSTOMER_A)
    assert result["release_state"] == "QUOTE_BLOCKED"
    assert doors[0]["materials"][0]["is_unmapped"] is True


def test_catalog_never_supplies_global_material_price_or_labour_minutes():
    import catalog
    assert all(item["unit_price_gbp"] is None and item["labour_minutes"] is None
               for item in catalog.PARTS_CATALOG.values())


def test_disclaimer_footer_line_1_is_above_line_2(tmp_path):
    class Capture:
        _pagesize = (842, 595)
        _pageNumber = 1
        def __init__(self): self.lines = []
        def saveState(self): pass
        def restoreState(self): pass
        def setTitle(self, *_): pass
        def setAuthor(self, *_): pass
        def setSubject(self, *_): pass
        def setFont(self, *_): pass
        def setFillColor(self, *_): pass
        def drawRightString(self, *_): pass
        def drawString(self, x, y, value): self.lines.append((value, y))
    capture = Capture()
    _QRFooterCanvas._draw_footer(capture, 1)
    assert capture.lines[0][1] > capture.lines[1][1]
    from generators import generate_client_tender_pack_pdf
    pdf = tmp_path / "footer.pdf"
    generate_client_tender_pack_pdf({"job_id": "fd_footer", "building_name": "Footer",
        "all_status_records": [{"door_id": "A-01", "status": "pass", "findings": "PASS finding"}]}, str(pdf))
    assert "Stage 1 Desktop Estimating Aid only" in " ".join(
        page.extract_text() or "" for page in PdfReader(str(pdf)).pages)


def test_wrapped_words_and_pass_findings_are_preserved():
    assert _normalise_pdf_cell("compartmentati\non") == "compartmentation"
    assert _normalise_pdf_cell("non-\nfire-rated") == "non-fire-rated"
    _, passed, *_ = main.process_extracted_doors([
        {"door_id": "A-GF-04", "status": "pass", "findings": "Door leaf and frame recorded satisfactory.",
         "required_works": "No remedial action", "page": 4},
        {"door_id": "A-L1-09", "status": "pass", "findings": "Door closer and latch recorded satisfactory.",
         "required_works": "No remedial action", "page": 7},
    ])
    by_id = {door["door_id"]: door for door in passed}
    assert by_id["A-GF-04"]["findings"] == "Door leaf and frame recorded satisfactory."
    assert by_id["A-L1-09"]["findings"] == "Door closer and latch recorded satisfactory."


def test_unmapped_proposed_action_survives_client_files(tmp_path):
    from generators import generate_client_tender_schedule, generate_client_tender_pack_pdf
    action = "Replace damaged smoke seal and adjust latch."
    info = {"job_id": "fd_action", "building_name": "Action Test",
        "all_status_records": [{"door_id": "A-01", "status": "fail", "findings": "Smoke seal damaged",
            "required_works": action, "remedial_action": action, "is_unmapped": True, "page": 1}]}
    xlsx, pdf = tmp_path / "action.xlsx", tmp_path / "action.pdf"
    generate_client_tender_schedule(info, str(xlsx))
    generate_client_tender_pack_pdf(info, str(pdf))
    wb = openpyxl.load_workbook(xlsx, data_only=False)
    values = [str(c.value or "") for row in wb.active.iter_rows() for c in row]
    assert any(action in value for value in values)
    wb.close()
    assert action in " ".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages)


def test_scope_only_excluded_door_has_no_safety_quarantine_reason():
    _, reasons = main.shared_review_decision([], [], [
        {"door_id": "A-L1-10", "reason": "External non-fire-rated timber door", "hazard_hold": False}
    ], None, 1, rates_source="profile_confirmed")
    assert not any("safety" in r.lower() or "quarantin" in r.lower() for r in reasons)


def test_deterministic_fail_actions_become_unmapped_candidates_with_strict_quantities():
    from app.engine.deterministic_parser import _door, _explicit_action_quantity

    cases = [
        ("A-GF-01", "Supply and fit 15x4mm combined fire & smoke perimeter seal (1 set).", 1),
        ("A-GF-02", "Supply and fit replacement EN 3-5 overhead fire door closer (1 unit).", 1),
        ("A-GF-03", "Replace 3x Grade 13 stainless steel fire hinges with intumescent pads (3 units).", 3),
        ("A-L1-07", "Supply and install new FD30S fire door leaf and frame assembly (1 doorset).", 1),
        ("A-L1-08", "Supply and fit drop-down acoustic/smoke threshold seal (1 unit).", 1),
    ]
    parsed = []
    for door_id, action, expected_qty in cases:
        record = _door({
            "door_id": door_id, "status": "FAIL", "proposed_action": action,
            "findings": "Synthetic finding",
        })
        assert record["proposed_action"] == action
        assert record["materials"] == [{
            "part_code": "UNMAPPED", "part_needed": action,
            "custom_description": action, "qty": expected_qty,
        }]
        parsed.append(record)

    failed, *_ = main.process_extracted_doors(parsed)
    by_id = {door["door_id"]: door for door in failed}
    assert [by_id[door_id]["materials"][0]["qty"] for door_id, _, _ in cases] == [1, 1, 3, 1, 1]
    assert [by_id[door_id]["materials"][0]["part_needed"] for door_id, action, _ in cases] == [action for _, action, _ in cases]
    assert _explicit_action_quantity("Supply and fit new EN 3-5 overhead closer") is None
    assert _explicit_action_quantity("Replace 2x Grade 13 hinges (3 units)") is None
    assert _explicit_action_quantity("Fit 15x4mm perimeter seal") is None
    assert _explicit_action_quantity("Replace FD30S leaf") is None
    assert _explicit_action_quantity("Replace 3x Grade 13 hinges (3 units)") == 3


def test_unmapped_action_alias_prices_only_after_exact_customer_confirmation():
    actions = [
        ("A-GF-01", "Supply and fit 15x4mm combined fire & smoke perimeter seal (1 set).", "RATE_TEST_A", "Set", "25.20", 30, 1),
        ("A-GF-02", "Supply and fit replacement EN 3-5 overhead fire door closer (1 unit).", "RATE_TEST_B", "Each", "68.00", 45, 1),
        ("A-GF-03", "Replace 3x Grade 13 stainless steel fire hinges with intumescent pads (3 units).", "RATE_TEST_C", "Each", "9.75", 15, 3),
        ("A-L1-07", "Supply and install new FD30S fire door leaf and frame assembly (1 doorset).", "RATE_TEST_D", "Doorset", "580.00", 240, 1),
        ("A-L1-08", "Supply and fit drop-down acoustic/smoke threshold seal (1 unit).", "RATE_TEST_E", "Each", "42.00", 45, 1),
    ]
    raw = []
    rows = []
    for door_id, action, sku, unit, rate, minutes, qty in actions:
        raw.append({
            "door_id": door_id, "status": "fail", "floor": "Synthetic",
            "rating": "FD30S", "findings": "Synthetic finding",
            "required_works": action, "proposed_action": action,
            "materials": [{"part_code": "UNMAPPED", "part_needed": action,
                           "custom_description": action, "qty": qty}],
        })
        rows.append({
            "customer_id": CUSTOMER_A, "canonical_sku": sku,
            "match_aliases": [action], "description": action, "unit": unit,
            "unit_material_rate_gbp": rate, "labour_minutes": minutes,
            "active": True, "confirmed_at": "2026-12-27T00:00:00Z",
        })
    failed, *_ = main.process_extracted_doors(raw)
    result = main.apply_customer_rate_cards(failed, rows, CUSTOMER_A)
    assert result["release_state"] == "READY"
    assert result["ready"] is True
    quote = main.calculate_quote({
        "rates": {"labour_rate_gbp": "50.00", "material_markup": "0.15",
                  "vat_rate": "0.20", "site_fee_gbp": None},
        "doors": failed,
    })
    assert quote["material_base_gbp"] == "744.45"
    assert quote["material_total_gbp"] == "856.12"
    assert quote["labour_minutes"] == 405
    assert quote["labour_gbp"] == "337.50"
    assert quote["net_total_gbp"] == "1193.62"
    assert quote["vat_total_gbp"] == "238.72"
    assert quote["gross_total_gbp"] == "1432.34"


def test_missing_or_conflicting_action_quantity_and_missing_customer_card_hold():
    from app.engine.deterministic_parser import _door

    for action in (
        "Supply and fit new EN 3-5 overhead closer",
        "Replace 2x Grade 13 hinges (3 units)",
    ):
        record = _door({"door_id": "A-HOLD-01", "status": "fail",
                        "proposed_action": action, "findings": "Synthetic"})
        assert record["materials"][0]["qty"] is None
        failed, *_ = main.process_extracted_doors([record])
        result = main.apply_customer_rate_cards(failed, [], CUSTOMER_A)
        assert result["release_state"] == "QUOTE_BLOCKED"
        assert failed[0]["materials"][0]["part_code"] == "UNMAPPED"
        assert failed[0]["materials"][0]["qty"] is None
        assert failed[0]["materials"][0]["part_needed"] == action

    action = "Supply and fit new EN 3-5 overhead closer"
    record = _door({"door_id": "A-HOLD-02", "status": "fail",
                    "proposed_action": action, "findings": "Synthetic"})
    failed, *_ = main.process_extracted_doors([record])
    assert failed[0]["materials"][0]["part_needed"] == action
    assert main.apply_customer_rate_cards(failed, [], CUSTOMER_A)["release_state"] == "QUOTE_BLOCKED"

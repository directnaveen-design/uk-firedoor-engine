# Synthetic Test Report — Track 1 Deterministic Mode

**Target:** `PRODUCTION_AI_ENABLED=false`  
**Branch:** `test/synthetic-suite-track1-20261221`  
**Base:** `main` at `84ae97fb5166e2fa4937c1703dc00dad7f872ac2`  
**Test module:** `tests/test_synthetic_suite.py`  
**Scope:** Synthetic data only; no live contractor records, production services, paid AI APIs, deployments, SQL statements, or migrations.

## Execution controls

- The test module sets `PRODUCTION_AI_ENABLED=false` before importing the engine.
- An autouse fixture replaces the NVIDIA and Gemini provider entry points with functions that immediately raise an assertion if called. Provider calls therefore cannot silently incur charges.
- Supabase route dependencies used by tests are monkeypatched with synthetic in-memory responses.
- PDF/XLSX outputs are written to pytest temporary directories.
- The repository CI workflow runs `python -m pytest -v tests/` on a pull request to `main`; the dedicated suite can be run directly with `pytest -v tests/test_synthetic_suite.py`.

## Case results

**Initial state:** Pending CI execution. Results below will be replaced with observed pytest outcomes and exact failure causes after the workflow completes. No PASS is claimed before execution.

| ID | Scenario | Test | Status |
|---|---|---|---|
| TEST-001 | Baseline regression, D001–D010 expected vs actual | `test_000_test001_baseline_regression_d001_d010_expected_vs_actual` | PENDING |
| 01 | Clean 40-door counts, materials, labour, net/VAT/gross | `test_001_clean_40_door_survey_exact_counts_and_quote_totals` | PENDING |
| 02 | Multiple defects remain one commercial door unit | `test_002_multiple_defects_on_one_door_remain_one_chargeable_door_unit` | PENDING |
| 03 | Paired/double doorset leaf and set counting | `test_003_paired_double_doorset_counting_uses_one_set_and_two_leaves` | PENDING |
| 04 | Duplicate/conflicting Door IDs hold without silent merge | `test_004_duplicate_or_conflicting_door_ids_force_validation_hold` | PENDING |
| 05 | Missing labour rate holds; no £55/hr fallback | `test_005_missing_labour_rate_holds_without_fifty_five_pound_default` | PENDING |
| 06 | Unknown SKU/spec blocks quote; quantity/price remain blank | `test_006_unknown_sku_holds_quote_and_keeps_qty_and_price_blank` | PENDING |
| 07 | NO ACCESS vs NOT INSPECTED remain distinct | `test_007_no_access_and_not_inspected_are_distinct_supported_statuses` | PENDING |
| 08 | ACM/AIB, M&E and steel scope quarantined/excluded | `test_008_asbestos_aib_and_steel_door_scope_are_quarantined` | PENDING |
| 09 | Formula-injection prefixes neutralized as text | `test_009_formula_injection_prefixes_are_neutralized_as_excel_text` | PENDING |
| 10 | Customer A/B isolation | `test_010_requote_route_rejects_cross_contractor_customer_id` | PENDING |
| 11 | Insufficient credits/overrun held without approval | `test_011_credit_overrun_and_insufficient_credits_hold_until_override` | PENDING |
| 12 | Four-file split, PDF/XLSX reconciliation, cached/static sheet values, forbidden strings/links | `test_012_four_file_deliverable_split_reconciliation_and_excel_caches` | PENDING |
| 13 | Repeat-run deterministic business content/calculations | `test_013_repeat_run_is_deterministic_for_business_content_and_totals` | PENDING |
| 14 | Provider disabled; callback/provider failure safe; HTTP 302 deduplicated | `test_014_provider_gate_and_http_302_do_not_create_duplicate_callback_drafts` | PENDING |
| 15 | Backup/snapshot restores exact profile version and pricing basis | `test_015_backup_snapshot_recovers_exact_profile_version_and_pricing_basis` | PENDING |

## TEST-001 expected/actual baseline

| Door ID | Expected status | Actual status |
|---|---|---|
| D001 | fail | Pending execution |
| D002 | pass | Pending execution |
| D003 | no_access | Pending execution |
| D004 | excluded | Pending execution |
| D005 | fail | Pending execution |
| D006 | pass | Pending execution |
| D007 | no_access | Pending execution |
| D008 | fail | Pending execution |
| D009 | excluded | Pending execution |
| D010 | pass | Pending execution |

## Known implementation risks observed before execution

These are source-inspection findings, **not pytest outcomes**:

1. `app/engine/validation_requote.py::calculate_quote` supplies `55` when `labour_rate_gbp` is absent; the requested `HOLD_NO_RATE` behaviour is not evident in this deterministic quote helper.
2. `generators.py::get_door_materials` coerces malformed quantities to `1` and unknown/unpriced material costs to `0.0`; blank output fields are not evident.
3. `main.py` declares `DoorStatus` as `pass | fail | no_access | excluded`; `not_inspected` is not in that schema.
4. `main.py::post_callback_with_retry` disables redirect following but retries a non-JSON 302 response; this can re-post a callback and risks duplicate draft side effects unless the receiving endpoint is idempotent.
5. The current visible generator API creates one workbook and one pre-work PDF, rather than the four requested named deliverables; the workbook is formula-driven and requests recalculation on open.
6. The visible overrun helper permits automatic capture for excesses of five doors or fewer, which differs from a strict hold for every insufficient-credit case.
7. The searched Python source and checked-in Phase 3 migration did not expose `PRODUCTION_AI_ENABLED`, `profile_version`, or `pricing_basis` fields.
8. `main.py::is_excluded_door` recognises asbestos/AIB/ACM and some M&E-only phrases; a steel-door-only description was not visibly covered by the inspected exclusion expression.

These findings are intentionally represented as executable assertions. A FAIL is a release-blocking gap, not a reason to weaken the assertion or convert it to a skip.

## Execution outcome

Awaiting GitHub Actions result for this draft PR. This report must be updated with the actual `pytest -v` summary, per-case PASS/FAIL, and exact failure messages. Until then, this document is an execution plan and source-inspection baseline, not evidence of a passing test run.

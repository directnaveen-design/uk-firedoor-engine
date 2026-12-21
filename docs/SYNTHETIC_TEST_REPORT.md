# Synthetic Test Report — Track 1 Deterministic Mode

**Result:** <span>FAIL — 8 synthetic acceptance cases failed</span>  
**Target:** `PRODUCTION_AI_ENABLED=false`  
**Branch:** `test/synthetic-suite-track1-20261221`  
**Draft PR:** [#23 — Track 1 synthetic pytest suite](https://github.com/directnaveen-design/uk-firedoor-engine/pull/23)  
**Base:** `main` at `84ae97fb5166e2fa4937c1703dc00dad7f872ac2`  
**Test commit executed:** `99a7b25afd3eadcb92f26534f3a11aa677912fad`  
**Workflow:** FireDoor Engine CI, run #162 (`50667107700`)  
**Test command:** `python -m pytest -v tests/`  
**Pytest summary:** `8 failed, 195 passed, 1 warning in 7.55s`

## Execution controls

- The test module sets `PRODUCTION_AI_ENABLED=false` before importing the engine.
- An autouse fixture replaces NVIDIA and Gemini provider entry points with test doubles. The provider-routing case also uses intercepted fakes and synthetic-only key strings; no external AI request was made.
- Supabase dependencies are monkeypatched with synthetic in-memory responses. There are no live customer or production database calls.
- PDF/XLSX artifacts are written to pytest temporary directories.
- No SQL statements or migrations were run. No deployment or merge was performed.
- GitHub Actions completed the repository policy checks, compileall, dependency pin check, Ruff, Bandit, and Trivy successfully. The workflow failed only at the pytest step.

## Case results

| ID | Scenario | Status | Observed result / exact root cause |
|---|---|---|---|
| TEST-001 | Baseline regression, D001–D010 expected vs actual | **PASS** | All ten extracted statuses matched their expected values; no review reasons. |
| 01 | Clean 40-door counts, materials, labour, net/VAT/gross | **PASS** | 40 doors; 40 material lines; 2,400 labour minutes; labour £2,400.00; material base £2,720.00; material total £3,128.00; net £5,628.00; VAT £1,125.60; gross £6,753.60. |
| 02 | Multiple defects remain one commercial door unit | **PASS** | One door record with two material lines remained one chargeable door ID. |
| 03 | Paired/double doorset leaf and set counting | **PASS** | A/B IDs expanded to two leaves; double-door SKU is configured with unit `Set`; display shows 2 leaves / 1 declared doorset. |
| 04 | Duplicate/conflicting Door IDs hold without silent merge | **PASS** | Duplicate ID detected; first response asks for re-extraction; retry response is `VALIDATION_HOLD`. |
| 05 | Missing labour rate holds; no £55/hr fallback | **FAIL** | `calculate_quote()` returned `REQUOTE_READY`, not `HOLD_NO_RATE`; inspected code defaults missing `labour_rate_gbp` to £55. |
| 06 | Unknown SKU/spec blocks quote; quantity/price remain blank | **FAIL** | Quote did return `HOLD_UNMAPPED`, but workbook normalisation populated quantity as `1` rather than blank (and normalises the unit price to £0.00). |
| 07 | NO ACCESS vs NOT INSPECTED remain distinct in schema, Excel, PDF and counts | **FAIL** | Canonical schema rejected `not_inspected`; both Excel and PDF also omitted the separate NOT_INSPECTED count/ID. Existing schema accepts only `pass`, `fail`, `no_access`, `excluded`. |
| 08 | ACM/AIB, M&E and steel scope quarantined/excluded | **FAIL** | ACM, AIB and M&E-interface-only descriptions were detected; a steel-door-only description returned `is_excluded=false`, so steel scope is not automatically quarantined by that rule. |
| 09 | Formula-injection prefixes neutralized as text | **PASS** | `=`, `+`, `-`, and `@` values were prefixed with an apostrophe and preserved as text. |
| 10 | Customer A/B isolation | **PASS** | Requote route returned HTTP 403 `Tenant mismatch` for Customer B attempting to access Customer A's job. |
| 11 | Insufficient credits/overrun held without approval | **FAIL** | A 1-door overrun (11 against a reservation of 10) returned `WITHIN_RESERVED_POOL`, not `HOLD_TOPUP`; the current helper allows up to five extra doors without an approval reference. |
| 12 | Four-file split, PDF/XLSX reconciliation, static cached sheet values, forbidden strings/links | **FAIL** | Missing `INTERNAL_QS_WORKBOOK_v1.xlsx` and `BOM_AND_JOINER_PACK_v1.xlsx`; tabs 1–4 contain formulas without cached values; workbook contains Tally links; PDF does not expose expected £165.84 gross and XLSX has no matching cached gross. |
| 13 | Repeat-run deterministic business content/calculations | **PASS** | Identical inputs returned identical quote content and output SHA-256. |
| 14 | Provider disabled; safe failure/no fallback; HTTP 302 does not duplicate callbacks | **FAIL** | No `PRODUCTION_AI_ENABLED` engine gate exists; with the environment set false, routing still attempted NVIDIA then Gemini (both intercepted by fakes); an HTTP 302 was retried three times, not stopped after one attempt. |
| 15 | Backup/snapshot restores exact profile version and pricing basis | **FAIL** | No persisted `profile_version` snapshot field was found in the inspected Python source and migrations; `pricing_basis` was also absent from the searched source. |

## TEST-001 expected vs actual baseline

| Door ID | Expected status | Actual status | Result |
|---|---|---|---|
| D001 | fail | fail | PASS |
| D002 | pass | pass | PASS |
| D003 | no_access | no_access | PASS |
| D004 | excluded | excluded | PASS |
| D005 | fail | fail | PASS |
| D006 | pass | pass | PASS |
| D007 | no_access | no_access | PASS |
| D008 | fail | fail | PASS |
| D009 | excluded | excluded | PASS |
| D010 | pass | pass | PASS |

## Deliverable case 12 — specific reconciliation findings

The generated files were inspected in a temporary directory. The existing generator created a client PDF and one workbook, but not the full requested 4-file split. The workbook's first four tabs contain formula cells, including `Executive_Dashboard!B6`, `C11:C18`, and `Carpenter_Schedule!G5`; openpyxl reports no cached values for these formulas. The workbook also includes Tally links. PDF text extraction did not find the expected gross amount `165.84`, and no XLSX cached numeric value matched it within £0.01.

## Release-blocking fixes indicated by this run

1. Add an explicit deterministic-mode gate so `PRODUCTION_AI_ENABLED=false` cannot enter NVIDIA/Gemini routing; preserve the existing DeepSeek UK lock.
2. Remove implicit £55/hour quoting when the contractor's rate card is absent; return `HOLD_NO_RATE`.
3. Preserve unmapped quantity/price as blank and keep the quote blocked.
4. Add `not_inspected` to the canonical model and carry its count/ID through workbook and PDF separately from NO_ACCESS.
5. Quarantine steel-door-only descriptions and ensure out-of-scope work is not emitted as active joinery instruction.
6. Apply the requested insufficient-credit HOLD unless a valid explicit override exists.
7. Produce the four named deliverables, use static values in workbook tabs 1–4, remove Tally links from deliverables, and reconcile PDF/XLSX totals to £0.01.
8. Treat HTTP 302 as an unconfirmed terminal/redirect response without automatically repeating a callback that may create another draft; add an idempotency guard at the delivery boundary.
9. Persist and recover both `profile_version` and `pricing_basis` in the job snapshot.

These are test findings. This PR intentionally changes tests and documentation only; production-engine fixes are not bundled into this suite-only change.

## Run evidence

- Run number: `162`
- Run ID: `50667107700`
- Executed head commit: `99a7b25afd3eadcb92f26534f3a11aa677912fad`
- Full workflow result: failure at `Run regression tests (pytest)`
- Pytest: `8 failed, 195 passed, 1 warning in 7.55s`
- Warning: Starlette deprecation warning for using httpx with `starlette.testclient`.

The PR remains **DRAFT** and must not be merged while any acceptance case is failing.

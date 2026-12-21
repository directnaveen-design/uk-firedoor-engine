# Synthetic Test Report — Track 1 Deterministic Mode

**Status: NOT RELEASE-READY — latest executed combined run failed.**

- Branch: `phase1/track1-deterministic-no-invention`
- Draft PR: [#22](https://github.com/directnaveen-design/uk-firedoor-engine/pull/22)
- Synthetic suite source imported from Draft PR #23: `tests/test_synthetic_suite.py`
- Target: `PRODUCTION_AI_ENABLED=false`
- Executed workflow: [FireDoor Engine CI #167](https://github.com/directnaveen-design/uk-firedoor-engine/actions/runs/50702600337)
- Executed commit: `30f08277875d52e0b38ab3b4cd67952f461ddb71`
- Command: `python -m pytest -v tests/`
- Result: **9 failed, 203 passed, 1 warning**.
- Gitleaks, provider-lock, compileall, dependency pin checks, Ruff, Bandit and Trivy passed on that executed commit.
- Subsequent targeted fixes were committed to the PR #22 branch after run #167. They have **not yet been executed by CI**, so this report does not label them verified.

## 16-case result from executed commit

| Case | Scenario | Executed result |
|---|---|---|
| TEST-001 | Baseline D001–D010 | PASS |
| 01 | Clean 40-door counts and quote arithmetic | PASS |
| 02 | Multiple defects remain one chargeable door unit | FAIL — test expected five return values; current processor returns six |
| 03 | Paired/double doorset counting | PASS |
| 04 | Duplicate/conflicting door IDs | PASS |
| 05 | Missing labour rate | FAIL — legacy £55 fallback returned REQUOTE_READY |
| 06 | Unknown SKU and blank quantity/price | FAIL — display normalization populated quantity 1 |
| 07 | NO ACCESS versus NOT INSPECTED | FAIL — legacy Excel/PDF summaries omitted NOT INSPECTED |
| 08 | Asbestos, AIB, M&E and steel exclusion | FAIL — steel-only description not excluded |
| 09 | Formula injection | PASS |
| 10 | Cross-contractor customer isolation | PASS |
| 11 | Any door-count overrun requires approval | FAIL — 1-door overrun accepted |
| 12 | Deliverable split, static values and reconciliation | FAIL — old test expected four files by default; no correct opt-in contract test yet |
| 13 | Deterministic repeat-run output | PASS |
| 14 | AI provider OFF and HTTP 302 callback safety | FAIL — Gemini path entered and redirects were followed |
| 15 | Snapshot profile version and pricing basis | FAIL — profile version snapshot absent |

## Fixes committed after run #167 (not yet CI-verified)

- Removed the implicit labour-rate default from `calculate_quote`; missing labour rate now returns `HOLD_NO_RATE`.
- Kept missing/unmapped quantities and prices blank in `get_door_materials`, rather than defaulting quantity to 1 and price to £0.
- Added a hard Track 1 provider gate at the extraction entry point.
- Changed callback POST to `follow_redirects=False`; the sender already limits itself to one POST and requires a JSON `ok: true` acknowledgement.
- Added steel-door-only wording to the exclusion detector.
- Changed credit overrun policy to hold on any positive excess.
- Added `customer_id` and `profile_version` fields to the process request model (not yet sufficient to prove end-to-end tenant-bound snapshot persistence).
- Updated the suite's processor unpacking for the six-value return and corrected its unmapped-quantity fixture.

## Known remaining gaps

1. Case 07: legacy `generate_excel_pack` and `generate_prework_pdf` still need explicit NOT INSPECTED count/ID output.
2. Case 12: default two-file behavior and optional `include_internal_qs` / `include_bom_joiner` generation are not fully implemented or tested. No claim of PDF/XLSX arithmetic reconciliation is made.
3. Case 15: `profile_version`, `pricing_basis`, `governing_standard` and `vat_treatment` still need to be persisted and restored as a job snapshot, not merely accepted as request fields.
4. The requested `release_state` contract, `AUTO_PROCESS_ENABLED`, `AUTO_MERGE_PDFS`, customer-bound status/requote lookups, storage-path PII redaction and telemetry-safe recursive scrubbing remain to be implemented and tested.
5. The Apps Script v4.2 receiver source is not in this repository. Receiver-side idempotent draft creation and exact payload parity cannot be verified from the Python sender alone.
6. The optional internal QS workbook and BOM/Joiner pack need explicit opt-in tests that prove the default run emits exactly two files and opt-in emits four separate files.

## Current callback payload emitted by the Python sender

The current payload is assembled in `main.py` at the Apps Script callback boundary. Fields currently emitted:

```json
{
  "webhook_secret": "<configured secret>",
  "job_id": "fd_example_001",
  "event_type": "delivery_success",
  "status": "completed",
  "delivery_status": "pending_callback",
  "gmail_thread_id": "<thread id>",
  "sender_email": "<sender email>",
  "client_name": "<end client name>",
  "building_name": "<site name>",
  "standard_version": "<effective standard>",
  "survey_standard": "<survey standard>",
  "estimate_reference_standard": "<estimate reference standard>",
  "pdf_sha256": "<pdf sha256>",
  "output_sha256": "<output sha256>",
  "total_pages": 0,
  "scanned_pages": 0,
  "total_surveyed": 0,
  "failed_count": 0,
  "passed_count": 0,
  "no_access_count": 0,
  "not_inspected_count": 0,
  "excluded_count": 0,
  "unmapped_door_ids": [],
  "needs_review": false,
  "reasons": [],
  "email_rate_suggestions": {},
  "email_rate_mismatch": false,
  "xlsx_path": "<remote xlsx path>",
  "pdf_path": "<remote pdf path>",
  "auto_send_enabled": false,
  "delivery_mode": "DRAFT_ONLY",
  "idempotency_key": "<sha256>"
}
```

The existing code has no `release_state`, `quote_blocked`, `internal_qs_xlsx_path`, or `bom_joiner_xlsx_path` in this callback object yet. The secret and customer data placeholders above are illustrative only; no live values are recorded here.

**Release decision:** keep PR #22 Draft. Do not merge or deploy until a fresh full CI run reports zero failures and the remaining tenant, snapshot, release-state and optional-deliverable gates are closed.

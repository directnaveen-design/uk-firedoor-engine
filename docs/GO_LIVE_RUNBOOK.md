# FDEST v2.3 Paid Launch — Go-Live Runbook

**Branch:** `release/fdest-v23-paid-launch` | **Active Production Host:** **Render** (`uvicorn main:app --host 0.0.0.0 --port $PORT`; `railway.toml` retained for portability) | **Healthcheck:** `GET /healthz`  
**Apps Script Verdict (`apps_script/Main.gs`):** Independent read-only audit passed commercial/VAT/GDPR checks (`job_failed` ack handled without fake `draft_id`). Back up the live Apps Script version before enabling live traffic.

---

## 1. Pre-Merge Render Env Vars & `/healthz` Check

Confirm these variables in **Render → Service → Environment** before merging/deploying:

| Variable | Required Value (Launch Week) | Purpose |
|---|---|---|
| `ENV` | `production` | Enables production strictness & hides `/docs` |
| `DRAFT_ONLY_MODE` | `true` | Locks outbound delivery to Gmail drafts only (toggle later via env var) |
| `ZERO_RETENTION_PURGE` | `true` | Purges `raw-surveys/` object & temp files in `finally` (warns on failure) |
| `DEEPSEEK_ENABLED` | `false` | UK GDPR lock (must remain `false`) |
| `PRODUCTION_AI_ENABLED` | `false` (Track 1) / `true` (Track 2 AI) | Deterministic-only vs Gemini OCR routing |
| `HMAC_REPLAY_STRICT` | `true` | Strict replay protection on internal endpoints |
| `SUPABASE_URL` / `SUPABASE_SECRET_KEY` | Live project credentials | Storage, rate cards, `compliance_jobs` |
| `N8N_CALLBACK_URL` | `https://...` (HTTPS required) | Apps Script / callback endpoint |
| `WEBHOOK_SECRET` | `>= 32` random chars | Webhook HMAC / header auth (`INTERNAL_WEBHOOK_SECRET` also accepted) |
| `GEMINI_PAID_API_KEY` | Required if `PRODUCTION_AI_ENABLED=true` | Primary extraction provider |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Optional ops alerts | Scrubbed internal hold/QA alerts |
| `BRAND_OPERATOR_NAME` | Your UK trading name | PDF/XLSX creator & footer label |

**Render Service Settings:** Start Command `uvicorn main:app --host 0.0.0.0 --port $PORT` | Health Check Path `/healthz`.

**Expected `GET /healthz` (`HTTP 200`):**
```json
{"config_present":true,"deepseek_enabled":false,"draft_only_mode":true,"font_ok":true,"font_source":"bundled","ready":true,"status":"ok","temp_dir_writable":true,"zero_retention_purge":true}
```
*(In local dev without Supabase secrets, `config_present` is `false` while `ready` stays `true`.)*

---

## 2. Live Gmail Staging Smoke Test (Draft Mode Only)

1. **Test A — `HOLD` email:** Send an email with Oakwood Court PDF (no approved rate card / unmapped items) to the intake inbox.
   - Expect: `release_state=QUOTE_BLOCKED`, **2 separate files** (`*_QS_REVIEW_SCHEDULE_v1.xlsx` + `*_QS_REVIEW_PACK_v1.pdf`, never ZIP), red `HOLD` banner, **zero `£`**, **zero `Commercial Summary`**, **zero `Total Payable`**, **0 credits deducted**, plain-text draft only.
2. **Test B — Clarification Reply → `READY`:** Reply on that same Gmail thread (`gmail_thread_id`, `parent_job_id`, `is_clarification_reply=true`) with confirmed rate profile + SKU mappings resolved.
   - Expect: **Not** blocked as duplicate replay; `release_state=READY`; `*_CLIENT_TENDER_SCHEDULE_v1.xlsx` + `*_CLIENT_TENDER_PACK_v1.pdf`; live formulas matching PDF to the penny; **1 credit deducted once** (0 on HOLD).

---

## 3. Instant 3-Command Rollback (Days 6–7)

If any unexpected regression occurs after merging to `main`:
```bash
git checkout main && git revert -m 1 HEAD --no-edit
git push origin main
# Render Dashboard -> Service -> Events -> previous green deploy -> Rollback (auto-redeploys on push)
```
*(Also keep `DRAFT_ONLY_MODE=true` until rollback `/healthz` returns `HTTP 200`.)*

---

## 4. 60-Second Soft-Launch Operator Checklist (First 5 Paying UK Jobs)

Before manually clicking **Send** on each draft, inspect these **5 items**:
1. **Header & Jurisdiction:** Client, Contractor, Site + Postcode, Survey Date (not run date), and England/Wales vs Scotland/NI footer match the source PDF.
2. **Door Count & Statuses:** Total surveyed doors and `PASS` / `FAIL` / `NO ACCESS` / `NOT INSPECTED` / `EXCLUDED` counts reconcile with the survey; check any `DUPLICATE_DOOR_CONFLICT` or `HOLD_EXTRACTION_INCOMPLETE` notes.
3. **Zero Leak on HOLD / Exact Penny Match on READY:** HOLD drafts have zero `£` and `QS_REVIEW_*` filenames; READY PDF totals (`Net`, `VAT`, `Total Payable`, DRC s.55A if applicable) match `Commercial_Summary!B32:B35` to the penny.
4. **PDF Visual Check:** Upright 2-line footer with `>= 12 mm` bottom margin, `DejaVuSans` symbols (`£`, `≥`, `•`), no clipped rows, single-line 64-char `XLSX_SHA256`.
5. **Privacy & Draft Format:** Zero resident names, phone numbers, NHS/NI numbers, or medical/mobility notes leaked; plain-text email addressed to the contractor (never end-client) with 2 separate attachments.

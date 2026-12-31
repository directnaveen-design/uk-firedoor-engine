# Read-Only Verification Checklist for `apps_script/Main.gs`

`apps_script/Main.gs` is not checked into `uk-firedoor-engine` yet. The Python backend on branch `release/fdest-v23-paid-launch` is now authoritative for PDF header metadata, rate-card binding, email sanitization, and HOLD filenames/banners.

Before live paid rollout, inspect `apps_script/Main.gs` **read-only** against every item below to confirm **0 changes** vs a **minimal diff**:

1. **Sender / `client_name` handling**
   - Does `Main.gs` pass `"Team"` or a Gmail display name handle as `client_name`?
   - Backend now rejects generic handles (`team`, `hi team`, `admin`, `info`, etc.) and prefers the PDF's `Client / End-User` header. Confirm `Main.gs` does not overwrite the PDF value when composing the draft subject/body.
2. **Gmail subject / `building_name` handling**
   - Does `Main.gs` pass raw `Fwd:` / `Re:` / bracketed Gmail subjects as `building_name`?
   - Backend now prefers the PDF's `Site Address` / `Project:` header and strips `Fwd:` / `Re:` prefixes. Confirm `Main.gs` uses `payload.building_name` from the callback response when drafting replies.
3. **`email_text` forwarding**
   - Does `Main.gs` truncate `email_text` below the rate card or strip forwarded threads?
   - Backend no longer throws HTTP 422 at 12,000 chars (accepts up to 500,000 chars and strips quoted history/disclaimers locally). Still verify `Main.gs` sends the active email body first.
4. **Attachment filtering & link-only emails**
   - Confirm `Main.gs` ignores inline signature images (`logo.png`, social icons, small inline PNG/JPG/GIF ≤80 KB).
   - Confirm it does not silently drop secondary attachments (separate rate card, addendum) or link-only emails (Google Drive / SharePoint / WeTransfer with 0 attachments — should trigger `HOLD_MISSING_ATTACHMENT`).
5. **Authoritative HOLD filenames & zero price leakage**
   - Backend emits `<SiteSlug>_<ShortRef>_QS_REVIEW_SCHEDULE_v1.xlsx` and `<SiteSlug>_<ShortRef>_QS_REVIEW_PACK_v1.pdf` for `HOLD` / `QUOTE_BLOCKED` / `NO_REMEDIALS_REQUIRED` runs.
   - Confirm `Main.gs` attaches those exact filenames from `xlsx_path` / `pdf_path` without renaming them back to `CLIENT_TENDER_PACK`, attaches **2 separate files** (never a `.zip`), uses **plain text only** (zero Markdown), never addresses the end-client, and includes **zero `£`, zero `Commercial Summary`, and zero `Total Payable`** in HOLD drafts.
6. **`DRAFT_ONLY` safety lock**
   - Confirm `Main.gs` ONLY calls `createDraft()` (never `.send()` / `GmailApp.sendEmail()`), especially checking both `delivery_success` and `job_failed` paths.
7. **Callback JSON contract & timeout**
   - Confirm `Main.gs` returns `{ok: true, draft_id: "...", draft_type: "admin_triage"|"client_reply", delivery_status: "held"|"drafted"}` within `< 60s` and deduplicates using `idempotency_key`.
   - Confirm `UrlFetchApp.fetch(...)` gracefully tolerates Railway cold starts and never triggers duplicate credit deductions on HTTP 5xx/timeout retries.
8. **Clarification-loop thread re-runs (`HOLD → Clarification Reply → READY`)**
   - Confirm replies on an existing `HOLD` Gmail thread pass `gmail_thread_id`, `parent_job_id`, and `is_clarification_reply: true` so the backend allows re-processing without false duplicate blocking or double-charging credits.
9. **Stale placeholder rates**
   - Confirm `Main.gs` sends `null` (not hardcoded `55.0` / `0.15` / `0.0` / `0.20`) when the customer profile is unconfirmed or absent, avoiding spurious mismatch alerts.

-- Fdest Track 1 compliance_jobs schema contract (documentation / reproducibility).
-- This migration records the additive schema already applied to the live Fdest
-- project. It has NOT been executed from this repository and MUST NOT be run
-- against production as part of the PR verification task.
--
-- Safe design: additive nullable columns or boolean columns with explicit
-- defaults; no table recreation, row rewrite, data deletion, or RLS changes.
-- The CHECK constraints below document the complete live application contract.

ALTER TABLE public.compliance_jobs
    ADD COLUMN IF NOT EXISTS pricing_basis text,
    ADD COLUMN IF NOT EXISTS profile_version text,
    ADD COLUMN IF NOT EXISTS vat_treatment text,
    ADD COLUMN IF NOT EXISTS cis_mentioned boolean DEFAULT false,
    ADD COLUMN IF NOT EXISTS include_internal_qs boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS include_bom_joiner boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS total_surveyed integer,
    ADD COLUMN IF NOT EXISTS failed_count integer,
    ADD COLUMN IF NOT EXISTS passed_count integer,
    ADD COLUMN IF NOT EXISTS no_access_count integer,
    ADD COLUMN IF NOT EXISTS not_inspected_count integer,
    ADD COLUMN IF NOT EXISTS excluded_count integer,
    ADD COLUMN IF NOT EXISTS release_state text,
    ADD COLUMN IF NOT EXISTS quote_blocked boolean,
    ADD COLUMN IF NOT EXISTS needs_review boolean,
    ADD COLUMN IF NOT EXISTS xlsx_path text,
    ADD COLUMN IF NOT EXISTS pdf_path text,
    ADD COLUMN IF NOT EXISTS output_pdf_sha256 text,
    ADD COLUMN IF NOT EXISTS output_xlsx_sha256 text,
    ADD COLUMN IF NOT EXISTS gmail_draft_id text,
    ADD COLUMN IF NOT EXISTS needs_db_reconcile boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS draft_status text,
    ADD COLUMN IF NOT EXISTS draft_created_at timestamptz,
    ADD COLUMN IF NOT EXISTS draft_error_code text;

-- The delivery states are shared by the callback / hold / Gmail draft lifecycle.
-- Replace the named constraint atomically so a prior narrower version cannot
-- silently reject one of the supported Track 1 states.
ALTER TABLE public.compliance_jobs
    DROP CONSTRAINT IF EXISTS compliance_jobs_delivery_status_check;
ALTER TABLE public.compliance_jobs
    ADD CONSTRAINT compliance_jobs_delivery_status_check
    CHECK (
        delivery_status IS NULL OR delivery_status IN (
            'pending',
            'delivering',
            'drafted',
            'sent',
            'delivered',
            'held',
            'pending_callback',
            'callback_failed',
            'callback_unconfirmed'
        )
    );

ALTER TABLE public.compliance_jobs
    DROP CONSTRAINT IF EXISTS compliance_jobs_draft_status_check;
ALTER TABLE public.compliance_jobs
    ADD CONSTRAINT compliance_jobs_draft_status_check
    CHECK (
        draft_status IS NULL OR draft_status IN (
            'PENDING',
            'DRAFT_READY',
            'DRAFT_FAILED',
            'HOLD_ADMIN_DRAFT',
            'ADMIN_QS_VERIFY_DRAFT'
        )
    );

COMMENT ON COLUMN public.compliance_jobs.release_state IS
    'Track 1 release gate: READY, HOLD, or QUOTE_BLOCKED.';
COMMENT ON COLUMN public.compliance_jobs.quote_blocked IS
    'True when missing/unmapped commercial inputs prevent a quote.';
COMMENT ON COLUMN public.compliance_jobs.output_pdf_sha256 IS
    'SHA-256 of the generated client tender PDF.';
COMMENT ON COLUMN public.compliance_jobs.output_xlsx_sha256 IS
    'SHA-256 of the generated static client tender schedule XLSX.';

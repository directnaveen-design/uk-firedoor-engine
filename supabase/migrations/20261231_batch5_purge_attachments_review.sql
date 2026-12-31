-- Batch 5 (P1-02, P1-08, P1-09): durable purge accounting, attachment snapshot,
-- persisted review provenance and the append-only review-clear audit trail.
-- Additive and idempotent: safe to re-run. Deliberately no BEGIN/COMMIT so the
-- file can be dry-run inside an outer BEGIN; ... ROLLBACK; block in the SQL Editor.

ALTER TABLE public.compliance_jobs
  ADD COLUMN IF NOT EXISTS attachments_meta jsonb,
  ADD COLUMN IF NOT EXISTS review_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN IF NOT EXISTS xray_passed boolean,
  ADD COLUMN IF NOT EXISTS priced_pack_ready boolean,
  ADD COLUMN IF NOT EXISTS pricing_rates_source text,
  ADD COLUMN IF NOT EXISTS quote_totals jsonb,
  ADD COLUMN IF NOT EXISTS purge_status text NOT NULL DEFAULT 'not_scheduled',
  ADD COLUMN IF NOT EXISTS purge_attempts integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS purge_last_error text,
  ADD COLUMN IF NOT EXISTS purge_next_retry_at timestamptz,
  ADD COLUMN IF NOT EXISTS purge_object_path text,
  ADD COLUMN IF NOT EXISTS review_cleared_at timestamptz,
  ADD COLUMN IF NOT EXISTS review_cleared_by text;

DO $block$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'compliance_jobs_purge_status_check'
    ) THEN
        ALTER TABLE public.compliance_jobs
            ADD CONSTRAINT compliance_jobs_purge_status_check
            CHECK (purge_status IN (
                'not_scheduled', 'purged', 'already_purged',
                'retry_scheduled', 'blocked', 'disabled'
            ));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'compliance_jobs_purge_attempts_check'
    ) THEN
        ALTER TABLE public.compliance_jobs
            ADD CONSTRAINT compliance_jobs_purge_attempts_check
            CHECK (purge_attempts >= 0);
    END IF;
END;
$block$;

CREATE INDEX IF NOT EXISTS compliance_jobs_purge_retry_idx
    ON public.compliance_jobs (purge_status, purge_next_retry_at);

-- Append-only audit of every audited QA hold clear.
CREATE TABLE IF NOT EXISTS public.admin_review_clear_audit (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id text NOT NULL,
    actor text NOT NULL,
    reason text NOT NULL,
    cleared_codes text[] NOT NULL DEFAULT '{}'::text[],
    prior_release_state text,
    requested_release_state text NOT NULL,
    prior_delivery_status text,
    output_pdf_sha256 text,
    output_xlsx_sha256 text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS admin_review_clear_audit_job_id_idx
    ON public.admin_review_clear_audit (job_id, created_at DESC);

CREATE OR REPLACE FUNCTION public.reject_admin_review_clear_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
BEGIN
    RAISE EXCEPTION 'admin_review_clear_audit is append-only; insert a compensating row instead'
        USING ERRCODE = '55000';
END;
$function$;

DROP TRIGGER IF EXISTS admin_review_clear_audit_append_only ON public.admin_review_clear_audit;
CREATE TRIGGER admin_review_clear_audit_append_only
    BEFORE UPDATE OR DELETE ON public.admin_review_clear_audit
    FOR EACH ROW EXECUTE FUNCTION public.reject_admin_review_clear_audit_mutation();

ALTER TABLE public.admin_review_clear_audit ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.admin_review_clear_audit FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.admin_review_clear_audit TO service_role;

NOTIFY pgrst, 'reload schema';

-- Batch 5 (P1-14): end-to-end lease-owner fencing on the existing
-- public.job_leases table. No second lease table is created: acquire_lease(),
-- heartbeat_lease() and reclaim_stale_leases() stay the only mutators, and this
-- file only adds a monotonic fencing generation plus a generation assert RPC.
-- Additive and idempotent: safe to re-run.

ALTER TABLE public.job_leases
  ADD COLUMN IF NOT EXISTS fencing_generation bigint NOT NULL DEFAULT 1;

DO $block$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'job_leases_fencing_generation_check'
    ) THEN
        ALTER TABLE public.job_leases
            ADD CONSTRAINT job_leases_fencing_generation_check
            CHECK (fencing_generation >= 1);
    END IF;
END;
$block$;

-- Every takeover (new owner) or re-lease after expiry must supersede the old
-- worker's token so its next write/callback aborts.
CREATE OR REPLACE FUNCTION public.bump_job_lease_fencing_generation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.worker_id IS DISTINCT FROM OLD.worker_id THEN
        NEW.fencing_generation := COALESCE(OLD.fencing_generation, 1) + 1;
    END IF;
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS job_leases_bump_fencing_generation ON public.job_leases;
CREATE TRIGGER job_leases_bump_fencing_generation
    BEFORE UPDATE ON public.job_leases
    FOR EACH ROW EXECUTE FUNCTION public.bump_job_lease_fencing_generation();

CREATE OR REPLACE FUNCTION public.assert_lease_fenced(
    p_job_id text,
    p_worker_id text,
    p_fencing_generation bigint
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
DECLARE
    v_now timestamptz := clock_timestamp();
BEGIN
    IF p_job_id IS NULL OR btrim(p_job_id) = ''
       OR p_worker_id IS NULL OR btrim(p_worker_id) = ''
       OR p_fencing_generation IS NULL THEN
        RETURN false;
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM public.job_leases AS l
        WHERE l.job_id = p_job_id
          AND l.worker_id = p_worker_id
          AND l.fencing_generation = p_fencing_generation
          AND l.lease_expires_at > v_now
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.assert_lease_fenced(text, text, bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.assert_lease_fenced(text, text, bigint) TO service_role;

NOTIFY pgrst, 'reload schema';

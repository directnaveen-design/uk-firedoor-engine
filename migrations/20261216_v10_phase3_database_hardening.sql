-- Phase 3 database hardening: durable leases, resumable chunks, delivery dedupe,
-- reusable estimating intelligence, quota accounting, and append-only credits.
-- Deliberately no BEGIN/COMMIT: PostgreSQL DDL is transactional and this file can
-- be dry-run inside an outer BEGIN; ... ROLLBACK; block in Supabase SQL Editor.

CREATE TABLE IF NOT EXISTS public.job_leases (
    job_id text PRIMARY KEY,
    worker_id text NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    heartbeat_at timestamptz NOT NULL DEFAULT now(),
    attempt_count integer NOT NULL DEFAULT 1 CHECK (attempt_count >= 1),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT job_leases_attempts_check CHECK (attempt_count <= max_attempts)
);
CREATE INDEX IF NOT EXISTS job_leases_lease_expires_at_idx
    ON public.job_leases (lease_expires_at);

CREATE TABLE IF NOT EXISTS public.job_chunks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id text NOT NULL,
    chunk_index integer NOT NULL CHECK (chunk_index >= 0),
    page_start integer NOT NULL CHECK (page_start >= 1),
    page_end integer NOT NULL CHECK (page_end >= page_start),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    extracted_json jsonb,
    sha256_hash text,
    error_code text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT job_chunks_job_chunk_unique UNIQUE (job_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS job_chunks_job_id_status_idx
    ON public.job_chunks (job_id, status);

-- customer_id is UUID, consistent with the UUID customer identifiers used by
-- the repository's tenant-scoping tests. No FK is declared because the checked-in
-- migrations do not define the production customers table/constraint.
CREATE TABLE IF NOT EXISTS public.delivered_jobs (
    job_id text PRIMARY KEY,
    gmail_message_id text NOT NULL UNIQUE,
    customer_id uuid NOT NULL,
    draft_id text,
    output_pdf_sha256 text NOT NULL,
    delivered_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS delivered_jobs_customer_id_idx
    ON public.delivered_jobs (customer_id);

CREATE TABLE IF NOT EXISTS public.alias_mappings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_alias text NOT NULL,
    canonical_value text NOT NULL,
    confidence numeric(5,4) NOT NULL DEFAULT 1.0
        CHECK (confidence >= 0 AND confidence <= 1),
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'review', 'disabled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT alias_mappings_source_alias_key UNIQUE (source_alias)
);

CREATE TABLE IF NOT EXISTS public.contractor_sku_overrides (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id uuid NOT NULL,
    contractor_sku text NOT NULL,
    canonical_sku text NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'review', 'disabled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT contractor_sku_overrides_customer_sku_key
        UNIQUE (customer_id, contractor_sku)
);

CREATE TABLE IF NOT EXISTS public.corrections (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id text NOT NULL,
    entity_type text NOT NULL,
    source_value text NOT NULL,
    corrected_value text NOT NULL,
    confidence numeric(5,4) NOT NULL DEFAULT 1.0
        CHECK (confidence >= 0 AND confidence <= 1),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT corrections_dedup_key
        UNIQUE (job_id, entity_type, source_value, corrected_value)
);
CREATE INDEX IF NOT EXISTS corrections_job_id_status_idx
    ON public.corrections (job_id, status);

CREATE TABLE IF NOT EXISTS public.prompt_versions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prompt_key text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    prompt_text text NOT NULL,
    sha256_hash text NOT NULL,
    status text NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'active', 'retired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT prompt_versions_key_version_unique UNIQUE (prompt_key, version),
    CONSTRAINT prompt_versions_key_hash_unique UNIQUE (prompt_key, sha256_hash)
);

CREATE TABLE IF NOT EXISTS public.api_quota (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL,
    quota_window text NOT NULL,
    quota_limit bigint NOT NULL CHECK (quota_limit > 0),
    quota_used bigint NOT NULL DEFAULT 0
        CHECK (quota_used >= 0 AND quota_used <= quota_limit),
    reset_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'paused', 'exhausted')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT api_quota_provider_window_unique UNIQUE (provider, quota_window)
);

-- Every new table is backend-only: RLS plus explicit privilege revocation.
ALTER TABLE public.job_leases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.job_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.delivered_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.alias_mappings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.contractor_sku_overrides ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.corrections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.prompt_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.api_quota ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.job_leases FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.job_chunks FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.delivered_jobs FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.alias_mappings FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.contractor_sku_overrides FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.corrections FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.prompt_versions FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.api_quota FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.job_leases TO service_role;
GRANT ALL ON TABLE public.job_chunks TO service_role;
GRANT ALL ON TABLE public.delivered_jobs TO service_role;
GRANT ALL ON TABLE public.alias_mappings TO service_role;
GRANT ALL ON TABLE public.contractor_sku_overrides TO service_role;
GRANT ALL ON TABLE public.corrections TO service_role;
GRANT ALL ON TABLE public.prompt_versions TO service_role;
GRANT ALL ON TABLE public.api_quota TO service_role;

CREATE OR REPLACE FUNCTION public.acquire_lease(
    p_job_id text,
    p_worker_id text,
    p_ttl_seconds integer DEFAULT 120
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
DECLARE
    v_lease public.job_leases%ROWTYPE;
    v_now timestamptz := clock_timestamp();
BEGIN
    IF p_job_id IS NULL OR btrim(p_job_id) = ''
       OR p_worker_id IS NULL OR btrim(p_worker_id) = '' THEN
        RAISE EXCEPTION 'job_id and worker_id are required' USING ERRCODE = '22023';
    END IF;
    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 3600 THEN
        RAISE EXCEPTION 'p_ttl_seconds must be between 1 and 3600' USING ERRCODE = '22023';
    END IF;

    -- Serialize first acquisition and expired-lease takeover for this job.
    PERFORM pg_advisory_xact_lock(hashtext(p_job_id)::bigint);

    SELECT * INTO v_lease
    FROM public.job_leases
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        INSERT INTO public.job_leases (
            job_id, worker_id, lease_expires_at, heartbeat_at,
            attempt_count, max_attempts, updated_at
        ) VALUES (
            p_job_id, p_worker_id, v_now + make_interval(secs => p_ttl_seconds),
            v_now, 1, 3, v_now
        );
        RETURN true;
    END IF;

    IF v_lease.lease_expires_at >= v_now THEN
        IF v_lease.worker_id <> p_worker_id THEN
            RETURN false;
        END IF;
        -- Idempotent reacquisition by the current owner does not consume an attempt.
        UPDATE public.job_leases
        SET lease_expires_at = v_now + make_interval(secs => p_ttl_seconds),
            heartbeat_at = v_now,
            updated_at = v_now
        WHERE job_id = p_job_id;
        RETURN true;
    END IF;

    IF v_lease.attempt_count >= v_lease.max_attempts THEN
        RETURN false;
    END IF;

    UPDATE public.job_leases
    SET worker_id = p_worker_id,
        lease_expires_at = v_now + make_interval(secs => p_ttl_seconds),
        heartbeat_at = v_now,
        attempt_count = attempt_count + 1,
        updated_at = v_now
    WHERE job_id = p_job_id;
    RETURN true;
END;
$function$;

CREATE OR REPLACE FUNCTION public.heartbeat_lease(
    p_job_id text,
    p_worker_id text,
    p_ttl_seconds integer DEFAULT 120
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
DECLARE
    v_now timestamptz := clock_timestamp();
BEGIN
    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 3600 THEN
        RAISE EXCEPTION 'p_ttl_seconds must be between 1 and 3600' USING ERRCODE = '22023';
    END IF;

    UPDATE public.job_leases
    SET lease_expires_at = v_now + make_interval(secs => p_ttl_seconds),
        heartbeat_at = v_now,
        updated_at = v_now
    WHERE job_id = p_job_id
      AND worker_id = p_worker_id
      AND lease_expires_at > v_now;
    RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.reclaim_stale_leases(p_limit integer DEFAULT 50)
RETURNS TABLE (
    job_id text,
    worker_id text,
    lease_expires_at timestamptz,
    attempt_count integer,
    max_attempts integer
)
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 500 THEN
        RAISE EXCEPTION 'p_limit must be between 1 and 500' USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    SELECT l.job_id, l.worker_id, l.lease_expires_at, l.attempt_count, l.max_attempts
    FROM public.job_leases AS l
    WHERE l.lease_expires_at < clock_timestamp()
      AND l.attempt_count < l.max_attempts
    ORDER BY l.lease_expires_at ASC
    LIMIT p_limit
    FOR UPDATE SKIP LOCKED;
END;
$function$;

REVOKE ALL ON FUNCTION public.acquire_lease(text, text, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.heartbeat_lease(text, text, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.reclaim_stale_leases(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.acquire_lease(text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.heartbeat_lease(text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.reclaim_stale_leases(integer) TO service_role;

CREATE OR REPLACE FUNCTION public.reject_credit_ledger_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $function$
BEGIN
    RAISE EXCEPTION 'credit_ledger is append-only; insert a reversing entry instead'
        USING ERRCODE = '55000';
END;
$function$;

-- Older isolated/test databases may not yet contain credit_ledger.
DO $block$
BEGIN
    IF to_regclass('public.credit_ledger') IS NOT NULL THEN
        EXECUTE 'DROP TRIGGER IF EXISTS credit_ledger_append_only ON public.credit_ledger';
        EXECUTE 'CREATE TRIGGER credit_ledger_append_only
                 BEFORE UPDATE OR DELETE ON public.credit_ledger
                 FOR EACH ROW EXECUTE FUNCTION public.reject_credit_ledger_mutation()';
    END IF;
END;
$block$;

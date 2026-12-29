"""Static safety checks for the Phase 3 PostgreSQL migration."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "20261216_v10_phase3_database_hardening.sql"

NEW_TABLES = (
    "job_leases",
    "job_chunks",
    "delivered_jobs",
    "alias_mappings",
    "contractor_sku_overrides",
    "corrections",
    "prompt_versions",
    "api_quota",
)


def _sql() -> str:
    assert MIGRATION.is_file(), f"Missing migration: {MIGRATION}"
    return MIGRATION.read_text(encoding="utf-8").lower()


def test_migration_is_present_and_transaction_wrapper_is_balanced():
    sql = _sql()
    begins = len(re.findall(r"^\s*begin\s*;", sql, re.MULTILINE))
    commits = len(re.findall(r"^\s*commit\s*;", sql, re.MULTILINE))
    rollbacks = len(re.findall(r"^\s*rollback\s*;", sql, re.MULTILINE))
    assert begins == commits + rollbacks
    # The migration intentionally leaves transaction ownership to its runner,
    # so it can be enclosed in BEGIN; ... ROLLBACK; for an editor dry run.
    assert begins == commits == rollbacks == 0


def test_all_required_tables_and_indexes_are_idempotent():
    sql = _sql()
    for table in NEW_TABLES:
        assert f"create table if not exists public.{table}" in sql
        assert f"alter table public.{table} enable row level security" in sql
        assert f"revoke all on table public.{table} from public, anon, authenticated" in sql
        assert f"grant all on table public.{table} to service_role" in sql

    assert "create index if not exists job_leases_lease_expires_at_idx" in sql
    assert "create index if not exists job_chunks_job_id_status_idx" in sql
    assert "create index if not exists delivered_jobs_customer_id_idx" in sql
    assert "unique (job_id, chunk_index)" in sql
    assert "gmail_message_id text not null unique" in sql


def test_chunk_schema_and_status_domain_are_guarded():
    sql = _sql()
    assert "id uuid primary key default gen_random_uuid()" in sql
    assert "status in ('pending', 'processing', 'completed', 'failed')" in sql
    assert "page_end >= page_start" in sql


def test_credit_ledger_is_append_only_and_safe_for_isolated_runs():
    sql = _sql()
    assert "to_regclass('public.credit_ledger') is not null" in sql
    assert "drop trigger if exists credit_ledger_append_only" in sql
    assert "before update or delete on public.credit_ledger" in sql
    assert "credit_ledger is append-only; insert a reversing entry instead" in sql


def test_all_lease_rpcs_are_search_path_pinned_and_privileged():
    sql = _sql()
    for function in ("acquire_lease", "heartbeat_lease", "reclaim_stale_leases"):
        assert f"create or replace function public.{function}" in sql
        match = re.search(
            rf"create or replace function public\.{function}\b(.*?)(?=create or replace function|$)",
            sql,
            re.DOTALL,
        )
        assert match, function
        assert "set search_path = public, pg_temp" in match.group(1), function
    assert "pg_advisory_xact_lock(hashtext(p_job_id)::bigint)" in sql
    assert "for update skip locked" in sql
    assert "attempt_count < l.max_attempts" in sql


def test_lease_functions_restrict_execution_to_service_role():
    sql = _sql()
    for signature in (
        "acquire_lease(text, text, integer)",
        "heartbeat_lease(text, text, integer)",
        "reclaim_stale_leases(integer)",
    ):
        assert f"revoke all on function public.{signature} from public, anon, authenticated" in sql
        assert f"grant execute on function public.{signature} to service_role" in sql


def test_compliance_jobs_totals_migration_is_additive_and_non_negative():
    migration = ROOT / "supabase" / "migrations" / "20261229_compliance_jobs_totals.sql"
    assert migration.is_file(), f"Missing migration: {migration}"
    sql = migration.read_text(encoding="utf-8").lower()
    assert "alter table public.compliance_jobs" in sql
    for column in ("net_total_gbp", "vat_total_gbp", "gross_total_gbp"):
        assert f"add column if not exists {column} numeric(12,2)" in sql
        assert f"check ({column} is null or {column} >= 0)" in sql
    assert "notify pgrst, 'reload schema'" in sql
    assert "enable row level security" not in sql
    assert "create policy" not in sql
    assert "drop policy" not in sql

-- v7.0 owner operations foundation. Additive and safe to re-run.
begin;

create table if not exists public.incidents (
    id uuid primary key default gen_random_uuid(),
    occurred_at timestamptz not null default now(),
    severity text not null,
    layer text not null,
    root_cause text,
    affected_job_id text,
    permanent_guard_type text,
    guard_reference text,
    status text not null default 'open',
    created_at timestamptz not null default now()
);

create table if not exists public.telegram_updates_seen (
    update_id bigint primary key,
    processed_at timestamptz not null default now()
);

create table if not exists public.telegram_audit_log (
    id bigserial primary key,
    chat_id text,
    command text,
    args text,
    outcome text,
    created_at timestamptz not null default now()
);

create table if not exists public.telegram_alert_outbox (
    id bigserial primary key,
    dedupe_key text unique,
    priority text,
    payload_json jsonb,
    status text not null default 'pending',
    attempts int not null default 0,
    last_error text,
    created_at timestamptz not null default now(),
    sent_at timestamptz
);

alter table public.incidents enable row level security;
alter table public.telegram_updates_seen enable row level security;
alter table public.telegram_audit_log enable row level security;
alter table public.telegram_alert_outbox enable row level security;

revoke all on table public.incidents, public.telegram_updates_seen,
    public.telegram_audit_log, public.telegram_alert_outbox from public, anon, authenticated;
grant all on table public.incidents, public.telegram_updates_seen,
    public.telegram_audit_log, public.telegram_alert_outbox to service_role;
grant usage, select on sequence public.telegram_audit_log_id_seq, public.telegram_alert_outbox_id_seq to service_role;

do $$
declare t text;
begin
  foreach t in array array['incidents','telegram_updates_seen','telegram_audit_log','telegram_alert_outbox']
  loop
    if not exists (
      select 1 from pg_policies
      where schemaname='public' and tablename=t and policyname=t || '_service_role_all'
    ) then
      execute format('create policy %I on public.%I for all to service_role using (true) with check (true)', t || '_service_role_all', t);
    end if;
  end loop;
end $$;

commit;

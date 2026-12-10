-- Initial status table. Access this table through the backend service-role key only.
create table if not exists public.compliance_jobs (
    job_id text primary key,
    status text not null default 'pending'
        check (status in ('pending', 'processing', 'completed', 'failed')),
    delivery_status text,
    updated_at timestamptz not null default now(),
    created_at timestamptz not null default now(),
    xlsx_url text,
    pdf_url text,
    extracted_doors_json jsonb not null default '[]'::jsonb,
    error_message text
);

create index if not exists compliance_jobs_status_updated_at_idx
    on public.compliance_jobs (status, updated_at);

alter table public.compliance_jobs enable row level security;

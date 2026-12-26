-- Customer-owned material and labour rate card. Rows remain inert until confirmed and activated.
create table if not exists public.customer_rate_cards (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null references public.customers(customer_id) on delete cascade,
    canonical_sku text not null check (canonical_sku = btrim(canonical_sku) and canonical_sku <> ''),
    match_aliases text[] not null default '{}'::text[],
    description text not null check (btrim(description) <> ''),
    unit text not null check (btrim(unit) <> ''),
    unit_material_rate_gbp numeric(12,2) not null check (unit_material_rate_gbp >= 0),
    labour_minutes integer not null check (labour_minutes >= 0),
    active boolean not null default false,
    confirmed_at timestamptz null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (customer_id, canonical_sku)
);
create index if not exists customer_rate_cards_confirmed_lookup_idx
    on public.customer_rate_cards (customer_id, canonical_sku)
    where active is true and confirmed_at is not null;
alter table public.customer_rate_cards enable row level security;
revoke all on table public.customer_rate_cards from anon, authenticated;
grant select on table public.customer_rate_cards to service_role;
comment on table public.customer_rate_cards is
    'Customer-isolated confirmed material and labour rates; no platform default pricing.';

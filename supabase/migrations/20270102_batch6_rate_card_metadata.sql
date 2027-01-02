-- Batch 6: versioned, customer-scoped rate-card metadata.
-- Legacy SKU rows remain valid and unversioned (NULL metadata); no hashes are inferred.
-- customer_id intentionally has no FK here: this additive metadata registry must not
-- assume a public.customers key shape beyond the already-established SKU table contract.

create table if not exists public.customer_rate_card_metadata (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null,
    rate_card_id text not null check (btrim(rate_card_id) <> ''),
    rate_card_version integer not null check (rate_card_version > 0),
    rate_card_hash text not null check (rate_card_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    unique (customer_id, rate_card_id, rate_card_version, rate_card_hash)
);

alter table public.customer_rate_cards
    add column if not exists rate_card_id text null,
    add column if not exists rate_card_version integer null,
    add column if not exists rate_card_hash text null;

-- Existing rows with all three fields NULL remain legacy/unversioned.
do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_cards_metadata_complete_ck'
          and conrelid = 'public.customer_rate_cards'::regclass
    ) then
        alter table public.customer_rate_cards
            add constraint customer_rate_cards_metadata_complete_ck
            check (
                (rate_card_id is null and rate_card_version is null and rate_card_hash is null)
                or
                (rate_card_id is not null and btrim(rate_card_id) <> ''
                 and rate_card_version is not null and rate_card_version > 0
                 and rate_card_hash is not null and rate_card_hash ~ '^[0-9a-f]{64}$')
            ) not valid;
    end if;
end $$;

-- Nullable composite FK: all-NULL legacy references remain valid; new bindings must resolve.
do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_cards_metadata_fk'
          and conrelid = 'public.customer_rate_cards'::regclass
    ) then
        alter table public.customer_rate_cards
            add constraint customer_rate_cards_metadata_fk
            foreign key (customer_id, rate_card_id, rate_card_version, rate_card_hash)
            references public.customer_rate_card_metadata
                (customer_id, rate_card_id, rate_card_version, rate_card_hash)
            not valid;
    end if;
end $$;

create index if not exists customer_rate_card_metadata_customer_lookup_idx
    on public.customer_rate_card_metadata (customer_id, rate_card_id, rate_card_version);

alter table public.customer_rate_card_metadata enable row level security;
revoke all on table public.customer_rate_card_metadata from anon, authenticated;
grant select on table public.customer_rate_card_metadata to service_role;

comment on table public.customer_rate_card_metadata is
    'Authoritative version registry. rate_card_hash must be computed from the canonical SKU/rate payload; legacy rows remain NULL/unversioned, never inferred.';
comment on column public.customer_rate_cards.rate_card_hash is
    'SHA-256 of the canonical authoritative rate-card payload; NULL means legacy/unversioned, never inferred.';

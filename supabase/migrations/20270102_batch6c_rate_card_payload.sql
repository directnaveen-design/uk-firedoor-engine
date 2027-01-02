-- Batch 6c: store the canonical payload whose digest is bound to customer SKU rows.
-- Existing metadata rows remain NULL until the authoritative card payload is backfilled.
alter table public.customer_rate_card_metadata
    add column if not exists rate_card_payload jsonb null;

do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_card_metadata_payload_object_ck'
          and conrelid = 'public.customer_rate_card_metadata'::regclass
    ) then
        alter table public.customer_rate_card_metadata
            add constraint customer_rate_card_metadata_payload_object_ck
            check (rate_card_payload is null or jsonb_typeof(rate_card_payload) = 'object')
            not valid;
    end if;
end $$;

comment on column public.customer_rate_card_metadata.rate_card_payload is
    'Canonical ContractorRateCard payload; runtime recomputes SHA-256 and fails closed on mismatch.';

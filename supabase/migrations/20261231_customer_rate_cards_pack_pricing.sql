-- Additive pack-pricing columns for customer-owned rate cards (P5-02 / P4-14 / P5-09).
-- Leaves RLS and existing rows intact; pack_rule / pack_size remain nullable until configured.
alter table public.customer_rate_cards
    add column if not exists pack_rule text null,
    add column if not exists pack_size integer null,
    add column if not exists allow_zero_rate boolean not null default false;

do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_cards_pack_rule_check'
          and conrelid = 'public.customer_rate_cards'::regclass
    ) then
        alter table public.customer_rate_cards
            add constraint customer_rate_cards_pack_rule_check
            check (pack_rule is null or pack_rule in ('UNIT', 'CEIL_PACK'));
    end if;

    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_cards_pack_size_check'
          and conrelid = 'public.customer_rate_cards'::regclass
    ) then
        alter table public.customer_rate_cards
            add constraint customer_rate_cards_pack_size_check
            check (pack_size is null or pack_size >= 1);
    end if;

    if not exists (
        select 1 from pg_constraint
        where conname = 'customer_rate_cards_ceil_pack_requires_size_check'
          and conrelid = 'public.customer_rate_cards'::regclass
    ) then
        alter table public.customer_rate_cards
            add constraint customer_rate_cards_ceil_pack_requires_size_check
            check (pack_rule is distinct from 'CEIL_PACK' or (pack_size is not null and pack_size >= 1));
    end if;
end $$;

comment on column public.customer_rate_cards.pack_rule is
    'Optional billing rule: UNIT (default) or CEIL_PACK (requires pack_size >= 1).';
comment on column public.customer_rate_cards.pack_size is
    'Positive integer units per pack; required when pack_rule = CEIL_PACK.';
comment on column public.customer_rate_cards.allow_zero_rate is
    'Explicit authorisation permitting unit_material_rate_gbp = 0 for non-LABOUR_EASE_ADJUST SKUs.';

notify pgrst, 'reload schema';

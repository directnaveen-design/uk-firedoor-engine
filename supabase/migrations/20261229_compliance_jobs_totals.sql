ALTER TABLE public.compliance_jobs
  ADD COLUMN IF NOT EXISTS net_total_gbp NUMERIC(12,2) CHECK (net_total_gbp IS NULL OR net_total_gbp >= 0),
  ADD COLUMN IF NOT EXISTS vat_total_gbp NUMERIC(12,2) CHECK (vat_total_gbp IS NULL OR vat_total_gbp >= 0),
  ADD COLUMN IF NOT EXISTS gross_total_gbp NUMERIC(12,2) CHECK (gross_total_gbp IS NULL OR gross_total_gbp >= 0);

NOTIFY pgrst, 'reload schema';

-- Allow safe retries when recording supplier-credit and revenue allocations.
-- Review and run manually after the RHV schema baseline has been applied.
BEGIN;
ALTER TABLE rhv.supplier_credit_allocation
  ADD COLUMN IF NOT EXISTS idempotency_key text UNIQUE;
ALTER TABLE rhv.revenue_receipt_allocation
  ADD COLUMN IF NOT EXISTS idempotency_key text UNIQUE;
COMMIT;

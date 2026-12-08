-- Product batch tracking policy and product-scoped delegated approval.
-- Apply manually after 014_finance_department_accounts_and_analytics.sql.
BEGIN;

ALTER TABLE rhv.product
  ADD COLUMN IF NOT EXISTS batch_tracking text NOT NULL DEFAULT 'none'
  CHECK (batch_tracking IN ('none','batch','expiry'));

ALTER TABLE rhv.delegation
  ADD COLUMN IF NOT EXISTS all_products boolean NOT NULL DEFAULT true;

ALTER TABLE rhv.supplier_bill
  ADD COLUMN IF NOT EXISTS delivery_status text NOT NULL DEFAULT 'not_received'
  CHECK (delivery_status IN ('not_received','partly_delivered','delivered'));

CREATE TABLE IF NOT EXISTS rhv.delegation_product (
  delegation_id uuid NOT NULL REFERENCES rhv.delegation(id) ON DELETE CASCADE,
  product_id uuid NOT NULL REFERENCES rhv.product(id),
  PRIMARY KEY (delegation_id,product_id)
);

CREATE INDEX IF NOT EXISTS delegation_product_product_idx
  ON rhv.delegation_product(product_id);

COMMIT;


-- 12 and 14 did not work
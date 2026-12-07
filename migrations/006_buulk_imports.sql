-- Optional Excel/CSV upload batches and pharmacy sale/ward detail.
-- Run manually after 005_allocation_idempotency.sql.
BEGIN;

INSERT INTO rhv.entity_type_registry(entity_type, description) VALUES
 ('import_batch','Operational data import batch'),
 ('pharmacy_dispense_detail','Pharmacy sold and ward-supplied quantities')
ON CONFLICT(entity_type) DO NOTHING;

CREATE TABLE rhv.import_batch (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  operation_type text NOT NULL CHECK (operation_type IN
    ('hr.employees','store.stock_count','finance.revenue','finance.expenses','pharmacy.daily_dispensing')),
  source_name text NOT NULL,
  file_sha256 char(64) NOT NULL,
  idempotency_key text NOT NULL UNIQUE,
  location_id uuid REFERENCES rhv.storage_location(id),
  reporting_date date NOT NULL,
  status text NOT NULL DEFAULT 'preview' CHECK(status IN ('preview','processed')),
  created_by uuid NOT NULL REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  processed_at timestamptz,
  result jsonb,
  UNIQUE(created_by,operation_type,file_sha256,location_id,reporting_date)
);

CREATE TABLE rhv.import_row (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  batch_id uuid NOT NULL REFERENCES rhv.import_batch(id) ON DELETE CASCADE,
  row_number integer NOT NULL CHECK(row_number > 0),
  raw_data jsonb NOT NULL,
  normalized_data jsonb,
  validation_errors jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_entity_type text,
  created_entity_id uuid,
  UNIQUE(batch_id,row_number)
);

CREATE INDEX import_batch_history_idx ON rhv.import_batch(created_by,created_at DESC);
CREATE INDEX import_batch_operation_idx ON rhv.import_batch(operation_type,status,created_at DESC);

CREATE TABLE rhv.pharmacy_dispense_detail (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  issue_line_id uuid NOT NULL REFERENCES rhv.pharmacy_issue_line(id),
  sold_quantity numeric(20,6) NOT NULL DEFAULT 0 CHECK(sold_quantity>=0),
  ward_quantity numeric(20,6) NOT NULL DEFAULT 0 CHECK(ward_quantity>=0),
  patient_pid text,
  ward_name text,
  ward_location_id uuid REFERENCES rhv.storage_location(id),
  sale_unit_price numeric(20,2) CHECK(sale_unit_price>=0),
  revenue_entry_id uuid REFERENCES rhv.revenue_entry(id),
  import_row_id uuid UNIQUE REFERENCES rhv.import_row(id),
  CHECK(sold_quantity+ward_quantity>0),
  CHECK((sold_quantity=0) OR (sale_unit_price IS NOT NULL AND nullif(trim(patient_pid),'') IS NOT NULL)),
  CHECK((ward_quantity=0) OR (nullif(trim(ward_name),'') IS NOT NULL AND ward_location_id IS NOT NULL)),
  CHECK((sold_quantity=0)=(revenue_entry_id IS NULL))
);

CREATE INDEX pharmacy_dispense_issue_line_idx ON rhv.pharmacy_dispense_detail(issue_line_id);
CREATE INDEX pharmacy_dispense_revenue_idx ON rhv.pharmacy_dispense_detail(revenue_entry_id);
COMMIT;

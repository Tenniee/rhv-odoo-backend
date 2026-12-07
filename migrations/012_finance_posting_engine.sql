-- Hospital chart of accounts, editable posting defaults and import categories.
-- Apply after 011_accounting_foundation.sql.
BEGIN;

ALTER TABLE rhv.accounting_account
  ADD COLUMN IF NOT EXISTS account_group text NOT NULL DEFAULT 'Unclassified',
  ADD COLUMN IF NOT EXISTS parent_account_id uuid REFERENCES rhv.accounting_account(id),
  ADD COLUMN IF NOT EXISTS allows_reconciliation boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS is_cash_account boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS is_control_account boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS posting_allowed boolean NOT NULL DEFAULT true,
  ADD COLUMN IF NOT EXISTS cash_flow_class text NOT NULL DEFAULT 'operating'
    CHECK (cash_flow_class IN ('operating','investing','financing','non_cash'));

ALTER TABLE rhv.journal_line
  ADD COLUMN IF NOT EXISTS department_id uuid REFERENCES rhv.department(id),
  ADD COLUMN IF NOT EXISTS partner_type text CHECK (partner_type IS NULL OR partner_type IN ('supplier','customer')),
  ADD COLUMN IF NOT EXISTS partner_id uuid;

ALTER TABLE rhv.revenue_entry ADD COLUMN IF NOT EXISTS category text NOT NULL DEFAULT 'general';
ALTER TABLE rhv.expense_entry ADD COLUMN IF NOT EXISTS category text NOT NULL DEFAULT 'general';

CREATE TABLE IF NOT EXISTS rhv.finance_account_role (
  role_key text PRIMARY KEY,
  label text NOT NULL,
  expected_account_type text NOT NULL CHECK (expected_account_type IN ('asset','liability','equity','revenue','expense')),
  account_id uuid NOT NULL REFERENCES rhv.accounting_account(id),
  updated_by uuid REFERENCES rhv.user_account(id),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rhv.finance_category_account (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entry_kind text NOT NULL CHECK (entry_kind IN ('revenue','expense')),
  category_key text NOT NULL CHECK (length(trim(category_key)) BETWEEN 1 AND 100),
  account_id uuid NOT NULL REFERENCES rhv.accounting_account(id),
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(entry_kind,category_key)
);

CREATE TABLE IF NOT EXISTS rhv.finance_product_category_account (
  product_category_id uuid PRIMARY KEY REFERENCES rhv.product_category(id),
  revenue_account_id uuid REFERENCES rhv.accounting_account(id),
  expense_account_id uuid REFERENCES rhv.accounting_account(id),
  inventory_account_id uuid REFERENCES rhv.accounting_account(id),
  updated_by uuid REFERENCES rhv.user_account(id),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (num_nonnulls(revenue_account_id,expense_account_id,inventory_account_id)>0)
);

CREATE TABLE IF NOT EXISTS rhv.accounting_posting_log (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_type text NOT NULL,
  source_id uuid NOT NULL,
  event_key text NOT NULL,
  journal_entry_id uuid NOT NULL UNIQUE REFERENCES rhv.journal_entry(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(source_type,source_id,event_key)
);

CREATE TABLE IF NOT EXISTS rhv.finance_accounting_exception (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_type text NOT NULL,
  source_id uuid NOT NULL,
  event_key text NOT NULL,
  message text NOT NULL,
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','dismissed')),
  created_at timestamptz NOT NULL DEFAULT now(),
  resolved_by uuid REFERENCES rhv.user_account(id),
  resolution_journal_entry_id uuid REFERENCES rhv.journal_entry(id),
  resolved_at timestamptz,
  resolution_note text,
  UNIQUE(source_type,source_id,event_key),
  CHECK ((status='open')=(resolved_at IS NULL))
);
ALTER TABLE rhv.finance_accounting_exception
  ADD COLUMN IF NOT EXISTS resolution_journal_entry_id uuid REFERENCES rhv.journal_entry(id);

CREATE INDEX IF NOT EXISTS journal_line_department_idx ON rhv.journal_line(department_id);
CREATE INDEX IF NOT EXISTS journal_line_partner_idx ON rhv.journal_line(partner_type,partner_id);
CREATE INDEX IF NOT EXISTS finance_category_account_lookup_idx
  ON rhv.finance_category_account(entry_kind,lower(category_key)) WHERE is_active;

-- Suggested hospital chart. Codes and names are editable setup data, not a claim
-- that these numbers are a statutory or universal chart of accounts.
INSERT INTO rhv.accounting_account(code,name,account_type,account_group,allows_reconciliation,is_cash_account,is_control_account,posting_allowed)
VALUES
 ('100000','Assets','asset','Assets',false,false,false,false),
 ('110000','Cash and cash equivalents','asset','Current assets',false,false,false,false),
 ('111000','Cash on hand','asset','Cash and cash equivalents',true,true,false,true),
 ('112000','Bank operating account','asset','Cash and cash equivalents',true,true,false,true),
 ('113000','Bank payroll account','asset','Cash and cash equivalents',true,true,false,true),
 ('114000','Card and electronic payment clearing','asset','Cash and cash equivalents',true,false,false,true),
 ('115000','Cash in transit','asset','Cash and cash equivalents',true,false,false,true),
 ('120000','Receivables','asset','Current assets',false,false,false,false),
 ('121000','Trade receivables','asset','Receivables',true,false,true,true),
 ('122000','Other receivables','asset','Receivables',true,false,false,true),
 ('123000','Allowance for doubtful receivables','asset','Receivables',false,false,false,true),
 ('124000','Staff advances and loans','asset','Receivables',true,false,false,true),
 ('125000','Supplier advances','asset','Receivables',true,false,false,true),
 ('130000','Inventory','asset','Current assets',false,false,false,false),
 ('131000','Pharmaceutical inventory','asset','Inventory',false,false,false,true),
 ('132000','Medical supplies inventory','asset','Inventory',false,false,false,true),
 ('133000','Laboratory and diagnostic inventory','asset','Inventory',false,false,false,true),
 ('134000','General stores inventory','asset','Inventory',false,false,false,true),
 ('135000','Inventory in transit','asset','Inventory',false,false,false,true),
 ('140000','Prepayments and recoverable taxes','asset','Current assets',false,false,false,false),
 ('141000','Prepaid expenses','asset','Prepayments and recoverable taxes',false,false,false,true),
 ('142000','Input tax recoverable','asset','Prepayments and recoverable taxes',true,false,false,true),
 ('150000','Property, plant and equipment','asset','Non-current assets',false,false,false,false),
 ('151000','Land and buildings','asset','Property, plant and equipment',false,false,false,true),
 ('152000','Medical equipment','asset','Property, plant and equipment',false,false,false,true),
 ('153000','Furniture and fittings','asset','Property, plant and equipment',false,false,false,true),
 ('154000','Vehicles and transport equipment','asset','Property, plant and equipment',false,false,false,true),
 ('155000','IT and communications equipment','asset','Property, plant and equipment',false,false,false,true),
 ('156000','Construction in progress','asset','Property, plant and equipment',false,false,false,true),
 ('157000','Accumulated depreciation','asset','Property, plant and equipment',false,false,false,true),
 ('160000','Other non-current assets','asset','Non-current assets',false,false,false,false),
 ('161000','Long-term deposits','asset','Other non-current assets',false,false,false,true),
 ('200000','Liabilities','liability','Liabilities',false,false,false,false),
 ('210000','Payables and accruals','liability','Current liabilities',false,false,false,false),
 ('211000','Trade payables','liability','Payables and accruals',true,false,true,true),
 ('212000','Goods received not invoiced','liability','Payables and accruals',true,false,false,true),
 ('213000','Supplier advances clearing','liability','Payables and accruals',true,false,false,true),
 ('214000','Accrued operating expenses','liability','Payables and accruals',true,false,false,true),
 ('215000','Payroll payable','liability','Payables and accruals',true,false,false,true),
 ('216000','Pension and benefit contributions payable','liability','Payables and accruals',true,false,false,true),
 ('220000','Taxes and statutory deductions payable','liability','Current liabilities',false,false,false,false),
 ('221000','Output tax payable','liability','Taxes and statutory deductions payable',true,false,false,true),
 ('222000','Withholding tax payable','liability','Taxes and statutory deductions payable',true,false,false,true),
 ('223000','Payroll taxes and deductions payable','liability','Taxes and statutory deductions payable',true,false,false,true),
 ('224000','Unapplied customer receipts','liability','Payables and accruals',true,false,false,true),
 ('230000','Current loans and lease liabilities','liability','Current liabilities',true,false,false,true),
 ('240000','Deferred revenue','liability','Current liabilities',true,false,false,true),
 ('250000','Long-term loans and lease liabilities','liability','Non-current liabilities',true,false,false,true),
 ('260000','Provisions and other liabilities','liability','Other liabilities',true,false,false,true),
 ('300000','Equity and accumulated funds','equity','Equity',false,false,false,false),
 ('310000','Opening balance and transition account','equity','Equity',true,false,false,true),
 ('320000','Accumulated surplus or retained earnings','equity','Equity',false,false,false,true),
 ('330000','Current year result','equity','Equity',false,false,false,true),
 ('340000','Capital and contributed funds','equity','Equity',true,false,false,true),
 ('350000','Restricted grants and funds','equity','Equity',true,false,false,true),
 ('400000','Operating revenue','revenue','Revenue',false,false,false,false),
 ('410000','Patient care and clinical services','revenue','Operating revenue',false,false,false,false),
 ('411000','Outpatient and consultation revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('412000','Inpatient and ward service revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('413000','Surgery and procedure revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('414000','Laboratory and diagnostic revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('415000','Pharmacy sales revenue','revenue','Operating revenue',false,false,false,true),
 ('416000','Theatre and specialist service revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('417000','Emergency and ambulance revenue','revenue','Patient care and clinical services',false,false,false,true),
 ('420000','Insurance, HMO and institutional revenue','revenue','Operating revenue',false,false,false,true),
 ('430000','Government and grant income','revenue','Other operating revenue',false,false,false,true),
 ('440000','Donations and restricted funding income','revenue','Other operating revenue',false,false,false,true),
 ('450000','Training and education revenue','revenue','Other operating revenue',false,false,false,true),
 ('490000','Other operating and non-operating income','revenue','Other income',false,false,false,true),
 ('500000','Cost of services and direct consumption','expense','Direct costs',false,false,false,false),
 ('511000','Cost of medicines sold','expense','Direct costs',false,false,false,true),
 ('512000','Medicines issued to wards and departments','expense','Direct costs',false,false,false,true),
 ('513000','Medical and surgical supplies consumed','expense','Direct costs',false,false,false,true),
 ('514000','Laboratory supplies consumed','expense','Direct costs',false,false,false,true),
 ('515000','Clinical outsourced services','expense','Direct costs',false,false,false,true),
 ('600000','Operating expenses','expense','Operating expenses',false,false,false,false),
 ('611000','Salaries and wages','expense','Personnel costs',false,false,false,true),
 ('612000','Allowances, overtime and locum costs','expense','Personnel costs',false,false,false,true),
 ('613000','Employer pension and staff benefits','expense','Personnel costs',false,false,false,true),
 ('621000','Utilities and power','expense','Facility costs',false,false,false,true),
 ('622000','Repairs and maintenance','expense','Facility costs',false,false,false,true),
 ('623000','Cleaning, laundry and waste management','expense','Facility costs',false,false,false,true),
 ('624000','Security and safety','expense','Facility costs',false,false,false,true),
 ('631000','Administration and office expenses','expense','Administration',false,false,false,true),
 ('632000','IT, software and communications','expense','Administration',false,false,false,true),
 ('633000','Insurance and professional fees','expense','Administration',false,false,false,true),
 ('634000','Transport and travel','expense','Administration',false,false,false,true),
 ('635000','Training and staff development','expense','Administration',false,false,false,true),
 ('641000','Depreciation expense','expense','Depreciation and finance costs',false,false,false,true),
 ('642000','Amortisation expense','expense','Depreciation and finance costs',false,false,false,true),
 ('651000','Interest and finance charges','expense','Depreciation and finance costs',false,false,false,true),
 ('661000','Bad debt expense','expense','Other expenses',false,false,false,true),
 ('671000','Loss on disposal and write-off','expense','Other expenses',false,false,false,true),
 ('681000','Other operating expenses','expense','Other expenses',false,false,false,true)
ON CONFLICT (code) DO NOTHING;

UPDATE rhv.accounting_account SET cash_flow_class='investing' WHERE code BETWEEN '150000' AND '169999';
UPDATE rhv.accounting_account SET cash_flow_class='financing' WHERE code BETWEEN '230000' AND '359999';

-- Default posting roles point to leaf accounts. Administrators can remap any role.
INSERT INTO rhv.finance_account_role(role_key,label,expected_account_type,account_id)
SELECT v.role_key,v.label,v.expected_type,a.id
FROM (VALUES
 ('cash_default','Default cash account','asset','111000'),
 ('bank_default','Default bank account','asset','112000'),
 ('receivable_trade','Trade receivables','asset','121000'),
 ('inventory_medicines','Pharmaceutical inventory','asset','131000'),
 ('inventory_supplies','Medical supplies inventory','asset','132000'),
 ('inventory_general','General stores inventory','asset','134000'),
 ('inventory_default','Default stock inventory','asset','134000'),
 ('tax_input','Input tax recoverable','asset','142000'),
 ('payable_trade','Trade payables','liability','211000'),
 ('goods_received_not_invoiced','Goods received not invoiced','liability','212000'),
 ('supplier_advances_clearing','Supplier advances clearing','asset','125000'),
 ('unapplied_receipts','Unapplied customer receipts','liability','224000'),
 ('tax_output','Output tax payable','liability','221000'),
 ('equity_opening','Opening balance account','equity','310000'),
 ('revenue_services','Patient service revenue','revenue','411000'),
 ('revenue_pharmacy','Pharmacy sales revenue','revenue','415000'),
 ('revenue_other','Other operating revenue','revenue','490000'),
 ('expense_general','Other operating expenses','expense','681000'),
 ('expense_medicines_consumed','Medicines consumed','expense','512000'),
 ('expense_medicines_sold','Cost of medicines sold','expense','511000'),
 ('expense_supplies_consumed','Medical supplies consumed','expense','513000'),
 ('expense_stock_consumption','General stock consumption','expense','513000'),
 ('expense_inventory_variance','Inventory variance','expense','671000'),
 ('inventory_gain','Inventory adjustment gain','revenue','490000')
) AS v(role_key,label,expected_type,account_code)
JOIN rhv.accounting_account a ON a.code=v.account_code
ON CONFLICT (role_key) DO NOTHING;

INSERT INTO rhv.finance_category_account(entry_kind,category_key,account_id)
SELECT v.entry_kind,v.category_key,a.id FROM (VALUES
 ('revenue','general','490000'),('revenue','patient_services','411000'),
 ('revenue','pharmacy_sales','415000'),('revenue','laboratory','414000'),
 ('revenue','ward_services','412000'),('revenue','grants','430000'),
 ('expense','general','681000'),('expense','medicines','512000'),
 ('expense','medical_supplies','513000'),('expense','laboratory_supplies','514000'),
 ('expense','payroll','611000'),('expense','utilities','621000'),
 ('expense','maintenance','622000'),('expense','administration','631000'),
 ('expense','depreciation','641000'),('expense','interest','651000')
) AS v(entry_kind,category_key,account_code)
JOIN rhv.accounting_account a ON a.code=v.account_code
ON CONFLICT(entry_kind,category_key) DO NOTHING;

CREATE TABLE IF NOT EXISTS rhv.finance_customer (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_code text NOT NULL UNIQUE,
  display_name text NOT NULL CHECK (length(trim(display_name)) BETWEEN 1 AND 200),
  customer_type text NOT NULL CHECK (customer_type IN ('patient','insurer','organisation','department','other')),
  tax_id text,
  email text,
  phone text,
  billing_address text,
  payment_terms_days integer NOT NULL DEFAULT 0 CHECK (payment_terms_days BETWEEN 0 AND 365),
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE rhv.cash_receipt ADD COLUMN IF NOT EXISTS customer_id uuid REFERENCES rhv.finance_customer(id);

CREATE TABLE IF NOT EXISTS rhv.finance_tax_rate (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code text NOT NULL UNIQUE,
  name text NOT NULL,
  rate_percent numeric(9,4) NOT NULL CHECK (rate_percent BETWEEN 0 AND 100),
  tax_type text NOT NULL CHECK (tax_type IN ('sales','purchase','both')),
  account_id uuid REFERENCES rhv.accounting_account(id),
  is_active boolean NOT NULL DEFAULT true,
  effective_from date NOT NULL DEFAULT current_date,
  effective_to date,
  CHECK (effective_to IS NULL OR effective_to >= effective_from)
);

CREATE TABLE IF NOT EXISTS rhv.customer_invoice (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_no text NOT NULL UNIQUE,
  customer_id uuid NOT NULL REFERENCES rhv.finance_customer(id),
  invoice_date date NOT NULL,
  due_date date NOT NULL,
  finance_period_id uuid NOT NULL REFERENCES rhv.finance_period(id),
  currency char(3) NOT NULL DEFAULT 'NGN' CHECK (currency='NGN'),
  description text NOT NULL,
  subtotal numeric(20,2) NOT NULL DEFAULT 0 CHECK (subtotal>=0),
  tax_total numeric(20,2) NOT NULL DEFAULT 0 CHECK (tax_total>=0),
  total numeric(20,2) NOT NULL DEFAULT 0 CHECK (total>=0),
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted','partially_paid','paid','reversed','cancelled')),
  department_id uuid REFERENCES rhv.department(id),
  source_type text,
  source_id uuid,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  posted_at timestamptz
);

CREATE TABLE IF NOT EXISTS rhv.customer_invoice_line (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_id uuid NOT NULL REFERENCES rhv.customer_invoice(id) ON DELETE RESTRICT,
  line_no integer NOT NULL CHECK (line_no>0),
  product_id uuid REFERENCES rhv.product(id),
  description text NOT NULL,
  category text NOT NULL DEFAULT 'patient_services',
  quantity numeric(20,6) NOT NULL CHECK (quantity>0),
  unit_price numeric(20,2) NOT NULL CHECK (unit_price>=0),
  tax_rate_id uuid REFERENCES rhv.finance_tax_rate(id),
  net_amount numeric(20,2) NOT NULL CHECK (net_amount>=0),
  tax_amount numeric(20,2) NOT NULL DEFAULT 0 CHECK (tax_amount>=0),
  line_total numeric(20,2) NOT NULL CHECK (line_total=net_amount+tax_amount),
  UNIQUE(invoice_id,line_no)
);

CREATE TABLE IF NOT EXISTS rhv.customer_credit_note (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  credit_note_no text NOT NULL UNIQUE,
  customer_id uuid NOT NULL REFERENCES rhv.finance_customer(id),
  invoice_id uuid NOT NULL REFERENCES rhv.customer_invoice(id),
  credit_date date NOT NULL,
  finance_period_id uuid NOT NULL REFERENCES rhv.finance_period(id),
  reason text NOT NULL CHECK (length(trim(reason))>=3),
  net_amount numeric(20,2) NOT NULL CHECK (net_amount>0),
  tax_amount numeric(20,2) NOT NULL DEFAULT 0 CHECK (tax_amount>=0),
  total numeric(20,2) GENERATED ALWAYS AS (net_amount+tax_amount) STORED,
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted','cancelled')),
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  posted_at timestamptz
);

CREATE TABLE IF NOT EXISTS rhv.customer_invoice_allocation (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  receipt_id uuid NOT NULL REFERENCES rhv.cash_receipt(id),
  invoice_id uuid NOT NULL REFERENCES rhv.customer_invoice(id),
  amount numeric(20,2) NOT NULL CHECK (amount>0),
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','reversed')),
  idempotency_key text NOT NULL UNIQUE,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rhv.finance_tax_transaction (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tax_rate_id uuid REFERENCES rhv.finance_tax_rate(id),
  source_type text NOT NULL,
  source_id uuid NOT NULL,
  journal_entry_id uuid NOT NULL REFERENCES rhv.journal_entry(id),
  tax_date date NOT NULL,
  tax_kind text NOT NULL CHECK (tax_kind IN ('output','input')),
  taxable_amount numeric(20,2) NOT NULL,
  tax_amount numeric(20,2) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS customer_invoice_customer_due_idx
  ON rhv.customer_invoice(customer_id,due_date,status);
CREATE INDEX IF NOT EXISTS finance_tax_transaction_date_idx
  ON rhv.finance_tax_transaction(tax_date,tax_kind);

CREATE OR REPLACE FUNCTION rhv.guard_customer_invoice_line() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE parent_id uuid; parent_status text;
BEGIN
  parent_id := CASE WHEN TG_OP='DELETE' THEN OLD.invoice_id ELSE NEW.invoice_id END;
  SELECT status INTO parent_status FROM rhv.customer_invoice WHERE id=parent_id FOR UPDATE;
  IF parent_status IS DISTINCT FROM 'draft' THEN
    RAISE EXCEPTION 'Only draft customer invoice lines can be changed';
  END IF;
  IF TG_OP='UPDATE' AND OLD.invoice_id<>NEW.invoice_id THEN
    RAISE EXCEPTION 'Invoice lines cannot be moved between invoices';
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS customer_invoice_line_guard ON rhv.customer_invoice_line;
CREATE TRIGGER customer_invoice_line_guard BEFORE INSERT OR UPDATE OR DELETE ON rhv.customer_invoice_line
FOR EACH ROW EXECUTE FUNCTION rhv.guard_customer_invoice_line();

CREATE OR REPLACE FUNCTION rhv.guard_customer_invoice() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE period_status text; period_start date; period_end date; n integer; subtotal_check numeric(20,2); tax_check numeric(20,2);
BEGIN
  IF TG_OP='INSERT' THEN
    IF NEW.status<>'draft' OR NEW.posted_at IS NOT NULL THEN RAISE EXCEPTION 'New invoices must begin as drafts'; END IF;
    SELECT status,starts_on,ends_on INTO period_status,period_start,period_end
      FROM rhv.finance_period WHERE id=NEW.finance_period_id FOR UPDATE;
    IF period_status IS DISTINCT FROM 'open' OR NEW.invoice_date NOT BETWEEN period_start AND period_end THEN
      RAISE EXCEPTION 'Invoice date must fall in an open finance period';
    END IF;
    RETURN NEW;
  END IF;
  IF OLD.status NOT IN ('draft') THEN
    IF (to_jsonb(NEW)-'status'-'posted_at') IS DISTINCT FROM (to_jsonb(OLD)-'status'-'posted_at') THEN
      RAISE EXCEPTION 'Posted invoice details are immutable';
    END IF;
    IF NEW.status NOT IN ('posted','partially_paid','paid','reversed','cancelled') THEN
      RAISE EXCEPTION 'Invalid invoice status transition';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.status='posted' THEN
    SELECT status,starts_on,ends_on INTO period_status,period_start,period_end
      FROM rhv.finance_period WHERE id=NEW.finance_period_id FOR UPDATE;
    IF period_status IS DISTINCT FROM 'open' OR NEW.invoice_date NOT BETWEEN period_start AND period_end THEN
      RAISE EXCEPTION 'Invoice date must fall in an open finance period';
    END IF;
    SELECT count(*),coalesce(sum(net_amount),0),coalesce(sum(tax_amount),0)
      INTO n,subtotal_check,tax_check FROM rhv.customer_invoice_line WHERE invoice_id=NEW.id;
    IF n=0 OR subtotal_check<>NEW.subtotal OR tax_check<>NEW.tax_total OR subtotal_check+tax_check<>NEW.total THEN
      RAISE EXCEPTION 'Invoice header totals do not match invoice lines';
    END IF;
    IF NEW.posted_at IS NULL THEN RAISE EXCEPTION 'Posted invoice timestamp is required'; END IF;
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS customer_invoice_guard ON rhv.customer_invoice;
CREATE TRIGGER customer_invoice_guard BEFORE INSERT OR UPDATE ON rhv.customer_invoice
FOR EACH ROW EXECUTE FUNCTION rhv.guard_customer_invoice();

CREATE OR REPLACE FUNCTION rhv.guard_customer_invoice_allocation() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE r rhv.cash_receipt%ROWTYPE; i rhv.customer_invoice%ROWTYPE; used_receipt numeric(20,2); used_invoice numeric(20,2); credit_used numeric(20,2);
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Invoice allocations are reversed by status, not deleted'; END IF;
  IF TG_OP='UPDATE' AND (NEW.receipt_id<>OLD.receipt_id OR NEW.invoice_id<>OLD.invoice_id) THEN
    RAISE EXCEPTION 'Allocation links cannot be changed';
  END IF;
  SELECT * INTO r FROM rhv.cash_receipt WHERE id=NEW.receipt_id FOR UPDATE;
  SELECT * INTO i FROM rhv.customer_invoice WHERE id=NEW.invoice_id FOR UPDATE;
  IF r.customer_id IS DISTINCT FROM i.customer_id THEN RAISE EXCEPTION 'Receipt and invoice must belong to the same customer'; END IF;
  IF i.status NOT IN ('posted','partially_paid') THEN RAISE EXCEPTION 'Invoice is not open for payment allocation'; END IF;
  SELECT coalesce(sum(amount),0) INTO used_receipt FROM rhv.customer_invoice_allocation
    WHERE receipt_id=NEW.receipt_id AND status='active' AND id IS DISTINCT FROM NEW.id;
  SELECT coalesce(sum(amount),0) INTO used_invoice FROM rhv.customer_invoice_allocation
    WHERE invoice_id=NEW.invoice_id AND status='active' AND id IS DISTINCT FROM NEW.id;
  SELECT coalesce(sum(total),0) INTO credit_used FROM rhv.customer_credit_note
    WHERE invoice_id=NEW.invoice_id AND status='posted';
  IF NEW.status='active' AND used_receipt+NEW.amount>r.amount THEN RAISE EXCEPTION 'Receipt over-allocation'; END IF;
  IF NEW.status='active' AND used_invoice+NEW.amount+credit_used>i.total THEN RAISE EXCEPTION 'Invoice over-allocation'; END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS customer_invoice_allocation_guard ON rhv.customer_invoice_allocation;
CREATE TRIGGER customer_invoice_allocation_guard BEFORE INSERT OR UPDATE OR DELETE ON rhv.customer_invoice_allocation
FOR EACH ROW EXECUTE FUNCTION rhv.guard_customer_invoice_allocation();

CREATE OR REPLACE FUNCTION rhv.guard_customer_credit_note() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE inv rhv.customer_invoice%ROWTYPE; period_status text; pstart date; pend date; used numeric(20,2);
BEGIN
  IF TG_OP='INSERT' THEN
    IF NEW.status<>'draft' OR NEW.posted_at IS NOT NULL THEN RAISE EXCEPTION 'New credit notes must begin as drafts'; END IF;
    RETURN NEW;
  END IF;
  IF OLD.status<>'draft' THEN
    IF (to_jsonb(NEW)-'status'-'posted_at') IS DISTINCT FROM (to_jsonb(OLD)-'status'-'posted_at') THEN
      RAISE EXCEPTION 'Posted customer credit notes are immutable';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.status='posted' THEN
    SELECT * INTO inv FROM rhv.customer_invoice WHERE id=NEW.invoice_id FOR UPDATE;
    IF inv.customer_id<>NEW.customer_id OR inv.status NOT IN ('posted','partially_paid','paid') THEN
      RAISE EXCEPTION 'Credit note must reference a posted invoice for the same customer';
    END IF;
    SELECT coalesce(sum(total),0) INTO used FROM rhv.customer_credit_note
      WHERE invoice_id=NEW.invoice_id AND status='posted' AND id IS DISTINCT FROM NEW.id;
    IF used+NEW.total>inv.total THEN RAISE EXCEPTION 'Customer credit notes exceed the original invoice total'; END IF;
    SELECT status,starts_on,ends_on INTO period_status,pstart,pend FROM rhv.finance_period
      WHERE id=NEW.finance_period_id FOR UPDATE;
    IF period_status IS DISTINCT FROM 'open' OR NEW.credit_date NOT BETWEEN pstart AND pend THEN
      RAISE EXCEPTION 'Credit note date must fall in an open finance period';
    END IF;
    IF NEW.posted_at IS NULL THEN RAISE EXCEPTION 'Posted credit note timestamp is required'; END IF;
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS customer_credit_note_guard ON rhv.customer_credit_note;
CREATE TRIGGER customer_credit_note_guard BEFORE INSERT OR UPDATE ON rhv.customer_credit_note
FOR EACH ROW EXECUTE FUNCTION rhv.guard_customer_credit_note();

INSERT INTO rhv.entity_type_registry(entity_type,description) VALUES
 ('finance_customer','Finance customer'),('customer_invoice','Customer invoice'),
 ('customer_credit_note','Customer credit note'),('finance_tax_rate','Tax rate')
ON CONFLICT(entity_type) DO NOTHING;

INSERT INTO rhv.permission(code,description,supports_department_scope,supports_location_scope) VALUES
 ('finance.accounting.configure','Configure accounting roles and categories',false,false)
ON CONFLICT(code) DO NOTHING;
INSERT INTO rhv.entity_type_registry(entity_type,description) VALUES
 ('product_category','Product category'),('finance_account_role','Finance account role'),
 ('finance_category_account','Finance category mapping')
ON CONFLICT(entity_type) DO NOTHING;
INSERT INTO rhv.role_permission(role_id,permission_id)
SELECT r.id,p.id FROM rhv.role r CROSS JOIN rhv.permission p
WHERE r.name='System Administrator' AND p.code='finance.accounting.configure'
ON CONFLICT DO NOTHING;

COMMIT;

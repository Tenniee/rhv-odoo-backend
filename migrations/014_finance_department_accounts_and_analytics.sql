-- Department revenue accounts, analytic values and revenue settlement sources.
-- Apply manually after 013_finance_import_description_rules.sql.
BEGIN;

CREATE TABLE IF NOT EXISTS rhv.finance_analytic_account (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dimension_key text NOT NULL CHECK (dimension_key ~ '^[a-z][a-z0-9_]{0,59}$'),
  code text NOT NULL CHECK (length(trim(code)) BETWEEN 1 AND 60),
  name text NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 160),
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (dimension_key,code),
  UNIQUE (id,dimension_key)
);

INSERT INTO rhv.finance_analytic_account(dimension_key,code,name)
VALUES ('patient_type','inpatient','Inpatient'),('patient_type','outpatient','Outpatient')
ON CONFLICT (dimension_key,code) DO NOTHING;

CREATE TABLE IF NOT EXISTS rhv.finance_department_revenue_account (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  department_id uuid NOT NULL REFERENCES rhv.department(id),
  service_key text NOT NULL DEFAULT 'general' CHECK (service_key ~ '^[a-z0-9][a-z0-9_-]{0,79}$'),
  account_id uuid NOT NULL REFERENCES rhv.accounting_account(id),
  reference_prefix text NOT NULL CHECK (reference_prefix ~ '^[A-Z0-9][A-Z0-9-]{0,19}$'),
  analytic_account_id uuid REFERENCES rhv.finance_analytic_account(id),
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (department_id,service_key),
  UNIQUE (reference_prefix)
);

ALTER TABLE rhv.revenue_entry
  ADD COLUMN IF NOT EXISTS revenue_account_id uuid REFERENCES rhv.accounting_account(id),
  ADD COLUMN IF NOT EXISTS revenue_source text NOT NULL DEFAULT 'credit'
    CHECK (revenue_source IN ('cash','bank','credit')),
  ADD COLUMN IF NOT EXISTS service_key text NOT NULL DEFAULT 'general'
    CHECK (service_key ~ '^[a-z0-9][a-z0-9_-]{0,79}$'),
  ADD COLUMN IF NOT EXISTS analytic_account_id uuid REFERENCES rhv.finance_analytic_account(id);

ALTER TABLE rhv.cash_receipt
  ADD COLUMN IF NOT EXISTS payment_source text NOT NULL DEFAULT 'bank'
    CHECK (payment_source IN ('cash','bank'));

CREATE TABLE IF NOT EXISTS rhv.journal_line_analytic_distribution (
  journal_line_id uuid NOT NULL REFERENCES rhv.journal_line(id) ON DELETE CASCADE,
  dimension_key text NOT NULL,
  analytic_account_id uuid NOT NULL,
  percentage numeric(7,4) NOT NULL CHECK (percentage > 0 AND percentage <= 100),
  PRIMARY KEY (journal_line_id,dimension_key,analytic_account_id),
  FOREIGN KEY (analytic_account_id,dimension_key)
    REFERENCES rhv.finance_analytic_account(id,dimension_key)
);

CREATE OR REPLACE FUNCTION rhv.guard_journal_line_analytic_distribution()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_line uuid; parent_status text;
BEGIN
  target_line := CASE WHEN TG_OP='DELETE' THEN OLD.journal_line_id ELSE NEW.journal_line_id END;
  SELECT j.status INTO parent_status FROM rhv.journal_line l
    JOIN rhv.journal_entry j ON j.id=l.journal_entry_id
    WHERE l.id=target_line FOR UPDATE OF j;
  IF parent_status IS DISTINCT FROM 'draft' THEN
    RAISE EXCEPTION 'Analytic distributions can only be changed on draft journals';
  END IF;
  IF TG_OP='UPDATE' AND OLD.journal_line_id<>NEW.journal_line_id THEN
    RAISE EXCEPTION 'An analytic distribution cannot be moved to another journal line';
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS journal_line_analytic_distribution_guard ON rhv.journal_line_analytic_distribution;
CREATE TRIGGER journal_line_analytic_distribution_guard
BEFORE INSERT OR UPDATE OR DELETE ON rhv.journal_line_analytic_distribution
FOR EACH ROW EXECUTE FUNCTION rhv.guard_journal_line_analytic_distribution();

CREATE OR REPLACE FUNCTION rhv.check_journal_analytic_distribution_total()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_line uuid; target_dimension text; distribution_total numeric(9,4);
BEGIN
  target_line := COALESCE(NEW.journal_line_id,OLD.journal_line_id);
  FOR target_dimension IN
    SELECT DISTINCT dimension_key FROM rhv.journal_line_analytic_distribution
    WHERE journal_line_id=target_line
  LOOP
    SELECT sum(percentage) INTO distribution_total
    FROM rhv.journal_line_analytic_distribution
    WHERE journal_line_id=target_line AND dimension_key=target_dimension;
    IF distribution_total <> 100 THEN
      RAISE EXCEPTION 'Analytic distribution for dimension % must total 100 percent', target_dimension;
    END IF;
  END LOOP;
  RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS journal_line_analytic_distribution_total ON rhv.journal_line_analytic_distribution;
CREATE CONSTRAINT TRIGGER journal_line_analytic_distribution_total
AFTER INSERT OR UPDATE OR DELETE ON rhv.journal_line_analytic_distribution
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION rhv.check_journal_analytic_distribution_total();

CREATE OR REPLACE FUNCTION rhv.check_department_revenue_account()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE account_type_value text; account_active boolean; can_post boolean;
BEGIN
  SELECT account_type,is_active,posting_allowed INTO account_type_value,account_active,can_post
  FROM rhv.accounting_account WHERE id=NEW.account_id;
  IF account_type_value IS DISTINCT FROM 'revenue' OR account_active IS DISTINCT FROM true
     OR can_post IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'Department revenue mappings must use an active posting revenue account';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS department_revenue_account_guard ON rhv.finance_department_revenue_account;
CREATE TRIGGER department_revenue_account_guard
BEFORE INSERT OR UPDATE OF account_id ON rhv.finance_department_revenue_account
FOR EACH ROW EXECUTE FUNCTION rhv.check_department_revenue_account();

INSERT INTO rhv.entity_type_registry(entity_type,description)
VALUES ('finance_department_revenue_account','Department revenue account mapping'),
       ('finance_analytic_account','Finance analytic value')
ON CONFLICT (entity_type) DO NOTHING;

COMMIT;

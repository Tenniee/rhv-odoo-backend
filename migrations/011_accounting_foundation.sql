-- Manual double-entry accounting foundation.
-- Apply after the core schema (0001_initial_schema.sql) and support migrations.
BEGIN;

CREATE TABLE IF NOT EXISTS rhv.accounting_account (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code text NOT NULL UNIQUE CHECK (length(trim(code)) BETWEEN 1 AND 32),
  name text NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 160),
  account_type text NOT NULL CHECK (account_type IN ('asset','liability','equity','revenue','expense')),
  description text,
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rhv.journal_entry (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  reference text NOT NULL UNIQUE CHECK (length(trim(reference)) BETWEEN 1 AND 120),
  description text NOT NULL CHECK (length(trim(description)) BETWEEN 1 AND 500),
  entry_date date NOT NULL,
  finance_period_id uuid NOT NULL REFERENCES rhv.finance_period(id),
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted')),
  source_type text,
  source_id uuid,
  reversal_of_id uuid UNIQUE REFERENCES rhv.journal_entry(id),
  idempotency_key text UNIQUE,
  created_by uuid REFERENCES rhv.user_account(id),
  posted_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  posted_at timestamptz,
  CHECK ((status = 'posted') = (posted_at IS NOT NULL AND posted_by IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS rhv.journal_line (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  journal_entry_id uuid NOT NULL REFERENCES rhv.journal_entry(id) ON DELETE RESTRICT,
  line_no integer NOT NULL CHECK (line_no > 0),
  account_id uuid NOT NULL REFERENCES rhv.accounting_account(id),
  description text NOT NULL CHECK (length(trim(description)) BETWEEN 1 AND 300),
  debit numeric(20,2) NOT NULL DEFAULT 0 CHECK (debit >= 0),
  credit numeric(20,2) NOT NULL DEFAULT 0 CHECK (credit >= 0),
  UNIQUE (journal_entry_id,line_no),
  CHECK ((debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0))
);

CREATE INDEX IF NOT EXISTS journal_entry_date_status_idx ON rhv.journal_entry(entry_date,status);
CREATE INDEX IF NOT EXISTS journal_entry_period_status_idx ON rhv.journal_entry(finance_period_id,status);
CREATE INDEX IF NOT EXISTS journal_line_account_entry_idx ON rhv.journal_line(account_id,journal_entry_id);

CREATE OR REPLACE FUNCTION rhv.guard_journal_line_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE parent_id uuid; parent_status text;
BEGIN
  parent_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.journal_entry_id ELSE NEW.journal_entry_id END;
  SELECT status INTO parent_status FROM rhv.journal_entry WHERE id = parent_id FOR UPDATE;
  IF parent_status IS NULL THEN
    RAISE EXCEPTION 'Journal entry does not exist';
  END IF;
  IF parent_status <> 'draft' THEN
    RAISE EXCEPTION 'Only draft journal lines can be changed';
  END IF;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  IF TG_OP = 'UPDATE' AND OLD.journal_entry_id <> NEW.journal_entry_id THEN
    RAISE EXCEPTION 'A journal line cannot be moved to another entry';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS journal_line_change_guard ON rhv.journal_line;
CREATE TRIGGER journal_line_change_guard
BEFORE INSERT OR UPDATE OR DELETE ON rhv.journal_line
FOR EACH ROW EXECUTE FUNCTION rhv.guard_journal_line_change();

CREATE OR REPLACE FUNCTION rhv.guard_journal_entry_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE period_status text; period_start date; period_end date; debits numeric(20,2); credits numeric(20,2); line_count integer;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'draft' OR NEW.posted_at IS NOT NULL OR NEW.posted_by IS NOT NULL THEN
      RAISE EXCEPTION 'New journal entries must start as drafts';
    END IF;
    SELECT status, starts_on, ends_on INTO period_status, period_start, period_end
      FROM rhv.finance_period WHERE id = NEW.finance_period_id FOR UPDATE;
    IF period_status IS NULL OR period_status <> 'open' OR NEW.entry_date NOT BETWEEN period_start AND period_end THEN
      RAISE EXCEPTION 'Journal date must be within an open finance period';
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.status <> 'draft' THEN
    RAISE EXCEPTION 'Only draft journal entries can be edited';
  END IF;

  IF NEW.status = 'posted' THEN
    SELECT status, starts_on, ends_on INTO period_status, period_start, period_end
      FROM rhv.finance_period WHERE id = NEW.finance_period_id FOR UPDATE;
    IF period_status IS DISTINCT FROM 'open' OR NEW.entry_date NOT BETWEEN period_start AND period_end THEN
      RAISE EXCEPTION 'Journal date must be within an open finance period';
    END IF;
    SELECT count(*), coalesce(sum(debit),0), coalesce(sum(credit),0)
      INTO line_count, debits, credits FROM rhv.journal_line WHERE journal_entry_id = NEW.id;
    IF line_count < 2 OR debits <= 0 OR debits <> credits THEN
      RAISE EXCEPTION 'Journal entry must contain at least two balanced lines';
    END IF;
    IF NEW.posted_at IS NULL OR NEW.posted_by IS NULL THEN
      RAISE EXCEPTION 'Posting user and timestamp are required';
    END IF;
  ELSIF NEW.posted_at IS NOT NULL OR NEW.posted_by IS NOT NULL THEN
    RAISE EXCEPTION 'Draft journal entries cannot have posting details';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS journal_entry_change_guard ON rhv.journal_entry;
CREATE TRIGGER journal_entry_change_guard
BEFORE INSERT OR UPDATE ON rhv.journal_entry
FOR EACH ROW EXECUTE FUNCTION rhv.guard_journal_entry_change();

INSERT INTO rhv.entity_type_registry(entity_type, description)
VALUES ('journal_entry','Journal entry'),('accounting_account','Chart of accounts entry')
ON CONFLICT (entity_type) DO NOTHING;

COMMIT;

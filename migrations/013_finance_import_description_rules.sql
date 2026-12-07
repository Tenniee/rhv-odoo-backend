-- Reuse Finance category decisions for repeat transaction descriptions.
-- Apply after 012_finance_posting_engine.sql.
BEGIN;

CREATE TABLE IF NOT EXISTS rhv.finance_import_description_rule (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entry_kind text NOT NULL CHECK (entry_kind IN ('revenue','expense')),
  description_key text NOT NULL CHECK (length(trim(description_key)) BETWEEN 1 AND 500),
  category_key text NOT NULL,
  is_active boolean NOT NULL DEFAULT true,
  created_by uuid REFERENCES rhv.user_account(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (entry_kind,description_key),
  FOREIGN KEY (entry_kind,category_key)
    REFERENCES rhv.finance_category_account(entry_kind,category_key)
);

CREATE INDEX IF NOT EXISTS finance_import_description_rule_lookup_idx
  ON rhv.finance_import_description_rule(entry_kind,description_key) WHERE is_active;

INSERT INTO rhv.entity_type_registry(entity_type,description)
VALUES ('finance_import_description_rule','Finance import description mapping')
ON CONFLICT (entity_type) DO NOTHING;

COMMIT;

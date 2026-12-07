-- System administration settings and explicit import review stages.
-- Run manually after 006_bulk_imports.sql.
BEGIN;
ALTER TABLE rhv.import_batch DROP CONSTRAINT IF EXISTS import_batch_status_check;
ALTER TABLE rhv.import_batch ADD CONSTRAINT import_batch_status_check
  CHECK (status IN ('preview','confirmed','awaiting_approval','approved','rejected','processed','reversed'));
ALTER TABLE rhv.import_batch ADD COLUMN IF NOT EXISTS confirmed_at timestamptz;
ALTER TABLE rhv.import_batch ADD COLUMN IF NOT EXISTS confirmed_by uuid REFERENCES rhv.user_account(id);
ALTER TABLE rhv.import_batch ADD COLUMN IF NOT EXISTS reversed_at timestamptz;
ALTER TABLE rhv.import_batch ADD COLUMN IF NOT EXISTS reversed_by uuid REFERENCES rhv.user_account(id);
ALTER TABLE rhv.import_batch ADD COLUMN IF NOT EXISTS reversal_reason text;

CREATE TABLE IF NOT EXISTS rhv.system_setting (
  setting_key text PRIMARY KEY,
  setting_value jsonb NOT NULL,
  updated_by uuid REFERENCES rhv.user_account(id),
  updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO rhv.system_setting(setting_key,setting_value) VALUES
 ('import_approval_policy', '{"hr.employees":false,"store.stock_count":false,"pharmacy.daily_dispensing":false}'::jsonb)
ON CONFLICT(setting_key) DO NOTHING;

INSERT INTO rhv.permission(code,description,supports_department_scope,supports_location_scope) VALUES
 ('sessions.read','View user sign-in sessions',false,false),
 ('sessions.revoke','Revoke user sign-in sessions',false,false),
 ('settings.manage','Manage supported system settings',false,false),
 ('imports.reverse','Reverse a processed import batch with a reason',false,false)
ON CONFLICT(code) DO NOTHING;
INSERT INTO rhv.role_permission(role_id,permission_id)
 SELECT r.id,p.id FROM rhv.role r CROSS JOIN rhv.permission p
 WHERE r.name='System Administrator' ON CONFLICT DO NOTHING;
COMMIT;

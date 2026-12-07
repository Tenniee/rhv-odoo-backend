-- RHV ERP auth support objects. Review and run manually in PostgreSQL.
-- Requires the base RHV schema and tables from rhv_erp_schema.sql.
BEGIN;

CREATE TABLE IF NOT EXISTS rhv.user_session (
  id uuid PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES rhv.user_account(id) ON DELETE CASCADE,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  revoked_at timestamptz
);

CREATE INDEX IF NOT EXISTS user_session_user_expiry_idx
  ON rhv.user_session(user_id, expires_at);

INSERT INTO rhv.entity_type_registry(entity_type, description) VALUES
  ('user_account', 'ERP user account'),
  ('role', 'Access role'),
  ('delegation', 'Delegated authority')
ON CONFLICT (entity_type) DO NOTHING;

INSERT INTO rhv.permission(code, description) VALUES
  ('users.password_reset', 'Set passwords for other user accounts'),
  ('users.read', 'View user accounts'),
  ('users.create', 'Create user accounts'),
  ('users.update', 'Update user accounts'),
  ('users.roles.manage', 'Assign roles to user accounts'),
  ('roles.read', 'View roles and permissions'),
  ('roles.manage', 'Create and configure roles'),
  ('delegations.manage', 'Grant and revoke delegated authority')
ON CONFLICT (code) DO NOTHING;

COMMIT;

-- Support returned approval tasks and finance period audit events.
-- Review and run manually after the RHV schema baseline has been applied.
BEGIN;
INSERT INTO rhv.entity_type_registry(entity_type,description)
VALUES ('finance_period','Finance accounting period')
ON CONFLICT(entity_type) DO NOTHING;
ALTER TABLE rhv.workflow_task DROP CONSTRAINT IF EXISTS workflow_task_status_ck;
ALTER TABLE rhv.workflow_task ADD CONSTRAINT workflow_task_status_ck
  CHECK (status IN ('pending','approved','rejected','cancelled','reassigned','completed','skipped','returned'));
ALTER TABLE rhv.workflow_task DROP CONSTRAINT IF EXISTS task_instance_version_fk;
ALTER TABLE rhv.workflow_task ADD CONSTRAINT task_instance_version_fk
  FOREIGN KEY(instance_id,version_id) REFERENCES rhv.workflow_instance(id,version_id)
  DEFERRABLE INITIALLY IMMEDIATE;
ALTER TABLE rhv.workflow_task DROP CONSTRAINT IF EXISTS task_step_version_fk;
ALTER TABLE rhv.workflow_task ADD CONSTRAINT task_step_version_fk
  FOREIGN KEY(step_id,version_id) REFERENCES rhv.workflow_step(id,version_id)
  DEFERRABLE INITIALLY IMMEDIATE;
COMMIT;
-- Permissions for the implemented organisation, catalogue and inventory endpoints.
-- Review and run manually after 001_auth_sessions.sql.
BEGIN;
INSERT INTO rhv.entity_type_registry(entity_type,description)
VALUES ('stock_movement','Stock movement')
ON CONFLICT(entity_type) DO NOTHING;
INSERT INTO rhv.permission(code,description,supports_department_scope,supports_location_scope) VALUES
 ('departments.read','View departments',false,false),
 ('departments.manage','Create and update departments',false,false),
 ('employees.read','View employee records',true,false),
 ('employees.manage','Create and update employee records',false,false),
 ('locations.read','View stock locations',false,true),
 ('locations.manage','Create and update stock locations',false,false),
 ('catalogue.read','View products, units and suppliers',false,false),
 ('catalogue.manage','Create and update products and catalogue records',false,false),
 ('inventory.read','View inventory balances and ledger',false,true),
 ('inventory.batches.manage','Register inventory batches',false,true),
 ('inventory.receipts.prepare','Prepare stock receipts',false,true),
 ('inventory.receipts.post','Post stock receipts',false,true),
 ('inventory.issues.prepare','Prepare stock issues',false,true),
 ('inventory.issues.post','Post stock issues',false,true),
 ('inventory.adjustments.manage','Prepare and apply authorised stock adjustments',false,true),
 ('inventory.transfers.manage','Dispatch and receive stock transfers',false,true),
 ('stock_requests.read','View stock requests',true,true),
 ('stock_requests.create','Create stock requests',true,false),
 ('stock_requests.approve','Approve stock requests',true,true),
 ('procurement.read','View procurement records',false,false),
 ('procurement.manage','Manage procurement records',false,false),
 ('finance.read','View finance records',false,false),
 ('finance.manage','Manage finance records',false,false),
 ('pharmacy.read','View pharmacy records',false,true),
 ('pharmacy.manage','Manage pharmacy records',false,true),
 ('hr.read','View HR records',true,false),
 ('hr.manage','Manage HR records',false,false),
 ('workflows.read','View workflow records',true,false),
 ('workflows.manage','Manage workflow definitions and tasks',false,false),
 ('audit.read','View audit history',false,false),
 ('analytics.read','View analytics and reports',true,true)
ON CONFLICT(code) DO NOTHING;
-- If the initial administrator already exists, give its system role the new permissions.
INSERT INTO rhv.role_permission(role_id,permission_id)
SELECT r.id,p.id FROM rhv.role r CROSS JOIN rhv.permission p
WHERE r.name='System Administrator'
ON CONFLICT DO NOTHING;
COMMIT;

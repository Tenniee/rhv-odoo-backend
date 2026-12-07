# Finance database setup (manual SQL)

The FastAPI finance pages require the accounting tables and posting rules from migrations `011` and `012`.

Run these in order in the PostgreSQL database used by the backend:

1. Confirm the RHV baseline schema and the existing support migrations are already applied.
2. Run `011_accounting_foundation.sql`.
3. Run `012_finance_posting_engine.sql`.
4. Run `013_finance_import_description_rules.sql` to enable remembered categories for Finance imports.
5. Run `014_finance_department_accounts_and_analytics.sql` to enable department revenue accounts, payment source selection and analytic dimensions.
6. Run `015_item_scoped_delegations_and_batch_tracking.sql` to enable stock-item scopes on delegated request approvals, configurable batch tracking on products, and linked-bill delivery status.

Run each file once, in a transaction-capable SQL client. Do not run Alembic and do not run either file against a different database than the backend's `DATABASE_URL` points to. These scripts create the chart of accounts, default hospital account mappings, double-entry journal tables, customer invoices/credits, tax rates, and the database integrity rules used by the new endpoints.

The backend creates automatic journals when supported transactions are posted or approved. A Finance import is reviewed and approved as one batch; after confirmation (and any configured single batch approval), the batch is applied together and its rows and journals are created in that operation. Users do not approve imported rows one by one.

Finance revenue uploads can use `revenue_head`, `service_type`, `revenue_source`, `amount`, `date`, and an optional `description`. Configure a department/service revenue account in Finance Posting Setup first. Legacy revenue sheets with `description`, `amount`, and `date` remain accepted. Expense uploads use `description`, `amount`, and `date`. Older sheets using `recognized_on` or `incurred_on` remain accepted.

Migration `013` stores reusable category choices by transaction description. Migration `014` stores department/service account and reference-prefix mappings, cash/bank choices, and analytic values. Finance users approve a clean Finance import as one batch; processing that batch posts each row with its generated journal, so staff do not need to approve every row separately. Any configured manager approval applies to the batch as one workflow item.

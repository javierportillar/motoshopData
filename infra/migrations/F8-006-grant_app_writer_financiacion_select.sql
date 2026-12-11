-- F8-006 grant_app_writer_financiacion_select.sql
-- Grants app_writer the SELECT it needs to evaluate the WHERE columns of the
-- annulment preflight UPDATE on `financiacion`. MySQL requires SELECT on every
-- column referenced in a WHERE clause; without it the preflight fails with
-- ERROR 1143/1142 on financed invoices (cash invoices skip that operation, so
-- the failure surfaced later on motanudoc).
--
-- Idempotent: GRANT is additive, so re-running this file is a no-op.
-- The table name is unqualified and resolves against the --database of the
-- session, so the same file applies to masvital and motoshop2024.
--
--   motoshop-app\api\.venv\Scripts\python.exe -m infra.migrations.run_migrations --database masvital
--   (use --database motoshop2024 on the MotoShop PC)

GRANT SELECT, UPDATE ON `financiacion` TO 'app_writer'@'localhost';

-- Read-only confirmation of the grant for the selected database.
SELECT TABLE_NAME, PRIVILEGE_TYPE
FROM information_schema.TABLE_PRIVILEGES
WHERE TABLE_SCHEMA = DATABASE()
  AND GRANTEE = "'app_writer'@'localhost'"
  AND TABLE_NAME = 'financiacion'
ORDER BY PRIVILEGE_TYPE;

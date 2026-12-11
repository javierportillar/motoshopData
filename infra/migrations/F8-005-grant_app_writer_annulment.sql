-- F8-005 · grant_app_writer_annulment
-- Minimal permissions needed to annul POS invoices in the legacy ERP.
--
-- Run locally on each ERP PC from the repository root, using a MySQL
-- administrator account. This PowerShell command prompts for its password:
--   Get-Content -Raw .\infra\migrations\F8-005-grant_app_writer_annulment.sql |
--     mysql --user root --password --database=masvital
-- Use --database=motoshop2024 on the MotoShop PC.
--
-- The SgHermes application user's password is unrelated. The API writes as
-- app_writer@localhost, which needs UPDATE on financing state and INSERT on
-- the cancellation audit table. No DELETE, broad schema grant, or GRANT OPTION.

GRANT UPDATE ON `financiacion` TO 'app_writer'@'localhost';
GRANT INSERT ON `motanudoc` TO 'app_writer'@'localhost';

-- Read-only confirmation of the two grants for the selected database.
SELECT TABLE_NAME, PRIVILEGE_TYPE
FROM information_schema.TABLE_PRIVILEGES
WHERE TABLE_SCHEMA = DATABASE()
  AND GRANTEE = "'app_writer'@'localhost'"
  AND TABLE_NAME IN ('financiacion', 'motanudoc')
ORDER BY TABLE_NAME, PRIVILEGE_TYPE;

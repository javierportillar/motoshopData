-- ============================================================
-- F11-001 · grants de app_writer para Maestros y clientes de la caja
--
-- Crear un tercero (Maestros -> Terceros o "Crear cliente nuevo" en la caja)
-- y crear/editar un producto (Maestros -> Productos) escriben con app_writer,
-- pero F8-004 sólo le dio permisos sobre facturación, inventario y numeración.
-- Sin estos grants MySQL responde 1142 ("INSERT command denied ... for table
-- 'terceros'") y la API devuelve 503 database_permission_denied.
--
-- DELETE se usa sólo para deshacer un alta que quedó a medias (limpieza del
-- motor de guardado) y para reemplazar correos, unidades, códigos de barras
-- y precios al editar.
--
-- Se aplica solo: infra/sync_db_grants.py corre en cada arranque de la API (en
-- las dos PC), ve qué le falta a app_writer y lo otorga con el usuario
-- privilegiado del .env. Llega con el despliegue normal; el resultado sale en
-- /health -> permisos_bd. Por eso este archivo sólo puede tener GRANT de tabla
-- a 'app_writer'@'localhost' (y SELECT de verificación).
--
-- A mano (si el .env no tiene un usuario que pueda dar permisos). Las tablas
-- no llevan base: se aplica sobre la base activa (MySQL 5.0 falla con ERROR
-- 1046 si no la hay):
--   mysql --user root -p --database=masvital -e "SOURCE infra/migrations/F11-001-grant_app_writer_maestros.sql"
--   mysql --user root -p --database=motoshop2024 -e "SOURCE infra/migrations/F11-001-grant_app_writer_maestros.sql"
--
-- Los grants de tabla rigen desde la siguiente sentencia de cada conexión:
-- no hace falta reiniciar la API.
--
-- Rollback:
--   REVOKE INSERT, UPDATE, DELETE ON `terceros` FROM 'app_writer'@'localhost';
--   REVOKE INSERT, DELETE ON `tercecorreo` FROM 'app_writer'@'localhost';
--   REVOKE INSERT, DELETE ON `productos` FROM 'app_writer'@'localhost';
--   REVOKE INSERT, DELETE ON `produndmeds` FROM 'app_writer'@'localhost';
--   REVOKE INSERT, DELETE ON `prodcodbars` FROM 'app_writer'@'localhost';
--   REVOKE INSERT, DELETE ON `preciosxpro` FROM 'app_writer'@'localhost';
-- ============================================================

-- Terceros (clientes de la caja y Maestros -> Terceros)
GRANT SELECT, INSERT, UPDATE, DELETE ON `terceros` TO 'app_writer'@'localhost';
GRANT SELECT, INSERT, DELETE ON `tercecorreo` TO 'app_writer'@'localhost';

-- Productos (Maestros -> Productos). F8-004 ya dio SELECT, UPDATE en productos.
GRANT SELECT, INSERT, UPDATE, DELETE ON `productos` TO 'app_writer'@'localhost';
GRANT SELECT, INSERT, DELETE ON `produndmeds` TO 'app_writer'@'localhost';
GRANT SELECT, INSERT, DELETE ON `prodcodbars` TO 'app_writer'@'localhost';
GRANT SELECT, INSERT, DELETE ON `preciosxpro` TO 'app_writer'@'localhost';

SELECT 'F11-001' AS migration, TABLE_NAME AS tabla,
       GROUP_CONCAT(PRIVILEGE_TYPE ORDER BY PRIVILEGE_TYPE) AS permisos
FROM information_schema.TABLE_PRIVILEGES
WHERE GRANTEE = "'app_writer'@'localhost'"
  AND TABLE_SCHEMA = DATABASE()
  AND TABLE_NAME IN ('terceros', 'tercecorreo', 'productos', 'produndmeds',
                     'prodcodbars', 'preciosxpro')
GROUP BY TABLE_NAME;

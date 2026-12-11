-- Databricks notebook source
-- MAGIC %md
-- MAGIC # 10 · mart_ventas_diarias_sku — agregación diaria por SKU
-- MAGIC
-- MAGIC Agregación diaria desde silver.fact_ventas_detalle + fact_ventas.
-- MAGIC JOIN con dim_producto y dim_bodega para nombres.
-- MAGIC Patrón idempotente: DELETE + INSERT por business_date.

-- COMMAND ----------

-- MAGIC %md
-- MAGIC ## 1 · Crear tabla si no existe

-- COMMAND ----------

CREATE TABLE IF NOT EXISTS motoshop.gold.mart_ventas_diarias_sku (
  business_date DATE,
  cod_producto STRING,
  nom_producto STRING,
  cod_bodega STRING,
  nom_bodega STRING,
  cantidad_total DOUBLE,
  valor_total DOUBLE,
  num_facturas INT
) USING DELTA PARTITIONED BY (business_date);

-- COMMAND ----------

-- MAGIC %md
-- MAGIC ## 2 · DELETE + INSERT (idempotente por business_date)

-- COMMAND ----------

INSERT OVERWRITE motoshop.gold.mart_ventas_diarias_sku
PARTITION (business_date)
WITH ventas AS (
  SELECT
    fv.business_date,
    fvd.cod_producto,
    COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
    fvd.cod_bodega,
    COALESCE(db.nombre_bodega, 'SIN NOMBRE') AS nom_bodega,
    SUM(fvd.cantidad) AS cantidad_total,
    SUM(fvd.total_detalle) AS valor_total,
    COUNT(DISTINCT fv.num_documento) AS num_facturas
  FROM motoshop.silver.fact_ventas_detalle fvd
  INNER JOIN motoshop.silver.fact_ventas fv
    ON fvd.num_documento = fv.num_documento
   AND fvd.cod_clase = fv.cod_clase
   AND fvd.business_date = fv.business_date
  LEFT JOIN motoshop.silver.dim_producto dp
    ON fvd.cod_producto = dp.cod_producto
  LEFT JOIN motoshop.silver.dim_bodega db
    ON fvd.cod_bodega = db.cod_bodega
  WHERE fvd.business_date >= DATE '2020-01-01'
    AND fvd.business_date <= CURRENT_DATE()
    AND fv.estado_documento <> 'A'
    AND fv.cod_clase <> 'S16'
  GROUP BY fv.business_date, fvd.cod_producto, dp.nombre_producto,
           fvd.cod_bodega, db.nombre_bodega
), devoluciones AS (
  SELECT r.business_date, r.cod_producto,
         COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
         r.cod_bodega,
         COALESCE(db.nombre_bodega, 'SIN NOMBRE') AS nom_bodega,
         SUM(cantidad) AS cantidad_devuelta,
         SUM(total_detalle) AS valor_devuelto
  FROM motoshop.silver.fact_ventas_devoluciones r
  LEFT JOIN motoshop.silver.dim_producto dp
    ON r.cod_producto = dp.cod_producto
  LEFT JOIN motoshop.silver.dim_bodega db
    ON r.cod_bodega = db.cod_bodega
  GROUP BY r.business_date, r.cod_producto, dp.nombre_producto,
           r.cod_bodega, db.nombre_bodega
)
SELECT
  COALESCE(v.business_date, d.business_date) AS business_date,
  COALESCE(v.cod_producto, d.cod_producto) AS cod_producto,
  COALESCE(v.nom_producto, d.nom_producto) AS nom_producto,
  COALESCE(v.cod_bodega, d.cod_bodega) AS cod_bodega,
  COALESCE(v.nom_bodega, d.nom_bodega) AS nom_bodega,
  ROUND(COALESCE(v.cantidad_total, 0) - COALESCE(d.cantidad_devuelta, 0), 2) AS cantidad_total,
  ROUND(COALESCE(v.valor_total, 0) - COALESCE(d.valor_devuelto, 0), 2) AS valor_total,
  COALESCE(v.num_facturas, 0) AS num_facturas
FROM ventas v
FULL OUTER JOIN devoluciones d
  ON d.business_date = v.business_date
 AND d.cod_producto = v.cod_producto
 AND d.cod_bodega = v.cod_bodega;

-- COMMAND ----------

-- MAGIC %md
-- MAGIC ## 3 · Validación

-- COMMAND ----------

SELECT
  COUNT(*) AS rows,
  MIN(business_date) AS min_date,
  MAX(business_date) AS max_date
FROM motoshop.gold.mart_ventas_diarias_sku;

-- COMMAND ----------

SELECT * FROM motoshop.gold.mart_ventas_diarias_sku LIMIT 10;

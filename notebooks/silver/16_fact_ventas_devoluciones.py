# Databricks notebook source
# MAGIC %md
# MAGIC # 16 · Devoluciones POS — S16 vinculadas a la factura afectada
# MAGIC
# MAGIC Hermes guarda las devoluciones POS en `notascxccxp` y las líneas con
# MAGIC productos/cantidades en `detnotcxccxp`. El `business_date` es el de la
# MAGIC factura original para que la venta histórica quede neteada en ese día.

# COMMAND ----------

CREATE TABLE IF NOT EXISTS motoshop.silver.fact_ventas_devoluciones (
  num_documento STRING,
  cod_clase STRING,
  business_date DATE,
  nota_num_documento STRING,
  nota_cod_clase STRING,
  nota_prefijo STRING,
  fecha_nota_ts TIMESTAMP,
  num_item INT,
  cod_producto STRING,
  nombre_detalle STRING,
  cantidad DOUBLE,
  valor_unitario DOUBLE,
  descuento_valor DOUBLE,
  iva_valor DOUBLE,
  total_detalle DOUBLE,
  total_nota DOUBLE,
  costo_producto DOUBLE,
  cod_bodega STRING
) USING DELTA PARTITIONED BY (business_date);

# COMMAND ----------

DELETE FROM motoshop.silver.fact_ventas_devoluciones;

# COMMAND ----------

INSERT INTO motoshop.silver.fact_ventas_devoluciones
WITH referencias AS (
  SELECT
    TRIM(numnot) AS nota_num_documento,
    TRIM(prenot) AS nota_prefijo,
    TRIM(codclas) AS nota_cod_clase,
    CAST(fecnot AS TIMESTAMP) AS fecha_nota_ts,
    TRIM(numfac) AS num_documento,
    TRIM(afeclas) AS cod_clase,
    TRIM(docafe) AS prefijo_factura,
    ABS(CAST(totnot AS DOUBLE)) AS total_nota
  FROM motoshop.bronze.notascxccxp
  WHERE TRIM(COALESCE(codclas, '')) = 'S16'
    AND TRIM(COALESCE(afeclas, '')) = 'S15'
    AND TRIM(COALESCE(numfac, '')) <> ''
    AND TRIM(COALESCE(estnot, 'B')) <> 'A'
), devoluciones AS (
  SELECT DISTINCT
    venta.num_documento,
    venta.cod_clase,
    venta.business_date,
    ref.nota_num_documento,
    ref.nota_cod_clase,
    ref.nota_prefijo,
    ref.fecha_nota_ts,
    CAST(detalle.numite AS INT) AS num_item,
    TRIM(detalle.codprod) AS cod_producto,
    detalle.nomdet AS nombre_detalle,
    ABS(CAST(detalle.candet AS DOUBLE)) AS cantidad,
    CAST(detalle.valuni AS DOUBLE) AS valor_unitario,
    CAST(detalle.dctpes AS DOUBLE) AS descuento_valor,
    CAST(detalle.ivapes AS DOUBLE) AS iva_valor,
    ABS(CAST(detalle.totdet AS DOUBLE)) AS total_detalle,
    ref.total_nota,
    CAST(detalle.cosprod AS DOUBLE) AS costo_producto,
    detalle.codbod AS cod_bodega
  FROM referencias ref
  INNER JOIN motoshop.silver.fact_ventas venta
    ON venta.num_documento = ref.num_documento
   AND venta.cod_clase = ref.cod_clase
   AND (ref.prefijo_factura = '' OR venta.prefijo = ref.prefijo_factura)
   AND venta.estado_documento <> 'A'
  INNER JOIN motoshop.bronze.detnotcxccxp detalle
    ON TRIM(detalle.numnot) = ref.nota_num_documento
   AND TRIM(detalle.codclas) = ref.nota_cod_clase
)
SELECT * FROM devoluciones;

# COMMAND ----------

SELECT COUNT(*) AS lineas_devolucion,
       COUNT(DISTINCT nota_num_documento) AS notas_credito
FROM motoshop.silver.fact_ventas_devoluciones;

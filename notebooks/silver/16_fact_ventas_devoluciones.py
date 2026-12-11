# Databricks notebook source
# MAGIC %md
# MAGIC # 16 · Devoluciones POS — S16 vinculadas a la factura afectada
# MAGIC
# MAGIC `detcuentas.docafe/clasafe` guarda la referencia de Hermes. Cada nota se
# MAGIC deduplica antes de asociar su cabecera y detalle, porque el asiento puede
# MAGIC repetir el vínculo en varias cuentas. El `business_date` es el de la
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
    TRIM(numnum) AS nota_num_documento,
    TRIM(prenum) AS nota_prefijo,
    TRIM(codclas) AS nota_cod_clase,
    TRIM(docafe) AS num_documento,
    TRIM(clasafe) AS cod_clase,
    MAX(TRIM(preafe)) AS prefijo
  FROM motoshop.bronze.detcuentas
  WHERE TRIM(COALESCE(codclas, '')) = 'S16'
    AND TRIM(COALESCE(clasafe, '')) <> ''
    AND TRIM(COALESCE(clasafe, '')) = 'S15'
    AND TRIM(COALESCE(docafe, '')) <> ''
    AND TRIM(COALESCE(estcue, 'B')) <> 'A'
  GROUP BY TRIM(numnum), TRIM(prenum), TRIM(codclas), TRIM(docafe), TRIM(clasafe)
), devoluciones AS (
  SELECT DISTINCT
    venta.num_documento,
    venta.cod_clase,
    venta.business_date,
    nota.num_documento AS nota_num_documento,
    nota.cod_clase AS nota_cod_clase,
    nota.prefijo AS nota_prefijo,
    nota.fecha_documento_ts AS fecha_nota_ts,
    detalle.num_item,
    detalle.cod_producto,
    detalle.nombre_detalle,
    ABS(detalle.cantidad) AS cantidad,
    detalle.valor_unitario,
    detalle.descuento_valor,
    detalle.iva_valor,
    ABS(detalle.total_detalle) AS total_detalle,
    ABS(nota.total_factura) AS total_nota,
    detalle.costo_producto,
    detalle.cod_bodega
  FROM referencias ref
  INNER JOIN motoshop.silver.fact_ventas venta
    ON venta.num_documento = ref.num_documento
   AND venta.cod_clase = ref.cod_clase
   AND (ref.prefijo = '' OR venta.prefijo = ref.prefijo)
   AND venta.estado_documento <> 'A'
  INNER JOIN motoshop.silver.fact_ventas nota
    ON nota.num_documento = ref.nota_num_documento
   AND nota.cod_clase = ref.nota_cod_clase
   AND nota.cod_clase = 'S16'
   AND (ref.nota_prefijo = '' OR nota.prefijo = ref.nota_prefijo)
   AND nota.estado_documento <> 'A'
  INNER JOIN motoshop.silver.fact_ventas_detalle detalle
    ON detalle.num_documento = nota.num_documento
   AND detalle.cod_clase = nota.cod_clase
)
SELECT * FROM devoluciones;

# COMMAND ----------

SELECT COUNT(*) AS lineas_devolucion,
       COUNT(DISTINCT nota_num_documento) AS notas_credito
FROM motoshop.silver.fact_ventas_devoluciones;

"""gold_mart_inventario_actual: compras reales - ventas + devoluciones."""

import duckdb

from pipeline.gold import mart_inventario_actual


def test_inventario_ignora_lo_que_no_es_compra_y_suma_devoluciones():
    con = duckdb.connect()
    con.execute(
        """
        CREATE TABLE silver_fact_compras AS SELECT * FROM (VALUES
            (DATE '2026-01-05', '100', 'S18', 'B'),
            (DATE '2026-01-06', '101', 'S18', 'A'),
            (DATE '2026-01-07', '394', 'S09', 'B'),
            (DATE '2026-01-08', '1',   'S12', 'B')
        ) t(business_date, num_documento, cod_clase, estado_documento);
        CREATE TABLE silver_fact_compras_detalle AS SELECT * FROM (VALUES
            ('A', DATE '2026-01-05', 10.0, '100', 'S18'),
            ('A', DATE '2026-01-06', 4.0,  '101', 'S18'),
            ('A', DATE '2026-01-07', 5.0,  '394', 'S09'),
            ('A', DATE '2026-01-08', 1.0,  '1',   'S12')
        ) t(cod_producto, business_date, cantidad, num_documento, cod_clase);
        CREATE TABLE silver_fact_ventas AS SELECT * FROM (VALUES
            (DATE '2026-01-10', 'V1', 'S04', 'B')
        ) t(business_date, num_documento, cod_clase, estado_documento);
        CREATE TABLE silver_fact_ventas_detalle AS SELECT * FROM (VALUES
            ('A', DATE '2026-01-10', 3.0, 'V1', 'S04')
        ) t(cod_producto, business_date, cantidad, num_documento, cod_clase);
        CREATE TABLE silver_fact_ventas_devoluciones AS
            SELECT 'A' AS cod_producto, DATE '2026-01-10' AS business_date, 2.0 AS cantidad;
        CREATE TABLE silver_dim_producto AS
            SELECT 'A' AS cod_producto, 'Kit' AS nombre_producto, '01' AS cod_bodega_default;
        CREATE TABLE silver_dim_bodega AS SELECT '01' AS cod_bodega, 'P' AS nombre_bodega;
        """
    )

    mart_inventario_actual(con)

    assert con.execute(
        "SELECT cod_producto, cantidad_actual FROM gold_mart_inventario_actual"
    ).fetchall() == [("A", 9.0)]

"""En MasVital el portal muestra la existencia de SgHermes, no compras - ventas.

La resta no ve las entradas y salidas manuales: 103 de sus 824 productos salían
con otro stock, algunos agotados sin estarlo.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

from motoshop_api.llm.tools import ToolExecutor
from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo, close_all_shared_connections

HOY = date.today()
COMPRA = HOY - timedelta(days=40)
VENTA = HOY - timedelta(days=3)

# (sku, existencia en SgHermes, comprado, vendido)
PRODUCTOS = [
    # Entrada manual: la resta da -2 y SgHermes tiene 40.
    ("ENTRADA", 40.0, 3.0, 5.0),
    # Salida manual: la resta da 8 y SgHermes ya no tiene.
    ("SALIDA", 0.0, 9.0, 1.0),
    # Se vende sin registrar compras: SgHermes lo deja en negativo.
    ("NEGATIVO", -6.0, 0.0, 6.0),
]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    db_path = tmp_path / "inventario_masvital.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE silver_fact_compras (
                business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                nit_proveedor VARCHAR, nombre_proveedor VARCHAR, estado_documento VARCHAR
            );
            CREATE TABLE silver_fact_compras_detalle (
                cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                costo_producto DOUBLE, num_documento VARCHAR, cod_clase VARCHAR
            );
            CREATE TABLE silver_fact_ventas (
                business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                estado_documento VARCHAR
            );
            CREATE TABLE silver_fact_ventas_detalle (
                cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                total_detalle DOUBLE, costo_producto DOUBLE, num_documento VARCHAR,
                cod_clase VARCHAR
            );
            CREATE TABLE silver_dim_producto (
                cod_producto VARCHAR, nombre_producto VARCHAR, presentacion VARCHAR,
                existencia DOUBLE, cod_bodega_default VARCHAR, costo_producto DOUBLE,
                costo_ultima_compra DOUBLE, precio_venta_con_iva DOUBLE,
                precio_venta_sin_iva DOUBLE, snapshot_date DATE
            );
            CREATE TABLE silver_dim_bodega (
                cod_bodega VARCHAR, nombre_bodega VARCHAR, snapshot_date DATE
            );
            CREATE TABLE gold_mart_abc_xyz (
                business_month VARCHAR, cod_producto VARCHAR, abc VARCHAR
            );
            CREATE TABLE gold_mart_rotacion_abc (
                business_month VARCHAR, cod_producto VARCHAR, categoria_abc VARCHAR
            );
            CREATE TABLE gold_alertas_quiebre (sku VARCHAR, urgencia VARCHAR);
            CREATE TABLE gold_mart_productos_dormidos (cod_producto VARCHAR);
            INSERT INTO silver_dim_bodega VALUES ('BD01', 'PRINCIPAL', CURRENT_DATE);
            """
        )
        con.execute(
            "INSERT INTO silver_fact_compras VALUES (?, 'C-1', 'S18', '900', 'PROVEEDOR', 'B')",
            [COMPRA],
        )
        con.execute("INSERT INTO silver_fact_ventas VALUES (?, 'V-1', 'S04', 'B')", [VENTA])
        for sku, existencia, comprado, vendido in PRODUCTOS:
            # MasVital no le pone bodega a los productos.
            con.execute(
                "INSERT INTO silver_dim_producto VALUES "
                "(?, ?, 'UND', ?, '', 100, 100, 200, 200, CURRENT_DATE)",
                [sku, sku.title(), existencia],
            )
            if comprado:
                con.execute(
                    "INSERT INTO silver_fact_compras_detalle VALUES (?, ?, ?, 100, 'C-1', 'S18')",
                    [sku, COMPRA, comprado],
                )
            con.execute(
                "INSERT INTO silver_fact_ventas_detalle VALUES "
                "(?, ?, ?, 1000, 100, 'V-1', 'S04')",
                [sku, VENTA, vendido],
            )
        con.execute(
            "CREATE TABLE gold_mart_inventario_actual AS "
            "SELECT cod_producto, existencia AS cantidad_actual FROM silver_dim_producto"
        )
    return db_path


@pytest.fixture
def repo(db_path: Path) -> DuckDBMetricsRepo:
    close_all_shared_connections()
    yield DuckDBMetricsRepo(db_path=db_path, tenant="masvital")
    close_all_shared_connections()


def test_comprar_y_optimizar_usan_la_existencia(repo: DuckDBMetricsRepo) -> None:
    items = {i["cod_producto"]: i for i in repo.get_inventario_overview()["items"]}

    assert {sku: i["stock"] for sku, i in items.items()} == {
        "ENTRADA": 40,
        "SALIDA": 0,
        "NEGATIVO": 0,
    }
    assert items["ENTRADA"]["accion"] != "comprar_ya"
    assert items["SALIDA"]["accion"] == "comprar_ya"


def test_resumen_suma_la_existencia_sin_restar_los_negativos(repo: DuckDBMetricsRepo) -> None:
    resumen = repo.get_inventory_summary()

    assert resumen.stock_total == 40
    assert resumen.num_productos == 1
    assert resumen.valor_total == 4000
    assert [b.nom_bodega for b in resumen.por_bodega] == ["PRINCIPAL"]


def test_detalle_y_plan_de_compras_usan_la_existencia(repo: DuckDBMetricsRepo) -> None:
    detalle = {i["cod_producto"]: i for i in repo.get_inventory_detail()["items"]}
    plan = {i.sku: i for i in repo.get_plan_compras().items}

    assert detalle["ENTRADA"]["stock_actual"] == 40
    assert detalle["SALIDA"]["stock_actual"] == 0
    assert "ENTRADA" not in plan
    assert plan["SALIDA"].cantidad_a_comprar == 1


def test_todas_las_pantallas_dan_el_mismo_stock(repo: DuckDBMetricsRepo) -> None:
    """La ficha del producto ya usaba la existencia; las demás no coincidían."""
    metrics = repo._query(
        f"WITH {repo._product_metrics_cte(90)} SELECT cod_producto, cantidad_actual FROM metrics"
    )
    detalle = repo.get_inventory_detail()["items"]

    assert {r["cod_producto"]: float(r["cantidad_actual"]) for r in metrics} == {
        i["cod_producto"]: i["stock_actual"] for i in detalle
    }


def test_el_asistente_da_el_mismo_total_que_el_resumen(
    repo: DuckDBMetricsRepo, db_path: Path
) -> None:
    asistente = ToolExecutor(duckdb_path=str(db_path), tenant="masvital")
    valor = asistente.get_inventory_value()

    assert valor["stock_total_unidades"] == 40
    assert valor["valor_total_cop"] == 4000
    assert asistente.get_inventario_por_bodega()["bodegas"] == [
        {"codigo": "BD01", "nombre": "PRINCIPAL", "unidades": 40, "valor_cop": 4000, "skus": 1}
    ]

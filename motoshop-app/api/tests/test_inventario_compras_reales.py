"""El inventario del portal cuadra con la existencia de SgHermes.

Solo suma compras reales (clase S18 y no anuladas) y devuelve al stock lo que
los clientes devolvieron (notas S16).

Las cotizaciones (S09), la clase S12 y las compras anuladas viven en la misma
tabla de SgHermes pero no entran mercancía: sumarlas mostraba stock de
productos agotados y a "CONSUMIDOR FINAL" como último proveedor.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo, close_all_shared_connections

HOY = date.today()
COMPRA = HOY - timedelta(days=40)
DESPUES = HOY - timedelta(days=20)
VENTA = HOY - timedelta(days=3)

# (fecha, número, clase, proveedor, estado)
ENCABEZADOS = [
    (COMPRA, "100", "S18", "900111111", "COEXITO SAS", "B"),
    (DESPUES, "101", "S18", "900111111", "COEXITO SAS", "A"),
    (DESPUES, "394", "S09", "222222222", "CONSUMIDOR FINAL", "B"),
    (DESPUES, "1", "S12", "222222222", "CONSUMIDOR FINAL", "B"),
]
# (sku, fecha, cantidad, costo, número, clase)
LINEAS = [
    ("SKU-A", COMPRA, 10.0, 500.0, "100", "S18"),
    ("SKU-A", DESPUES, 4.0, 900.0, "101", "S18"),
    ("SKU-A", DESPUES, 5.0, 950.0, "394", "S09"),
    # Agotado de verdad: compró 2, vendió 2; el resto son una cotización y S12.
    ("SKU-B", COMPRA, 2.0, 100.0, "100", "S18"),
    ("SKU-B", DESPUES, 6.0, 100.0, "394", "S09"),
    ("SKU-B", DESPUES, 1.0, 100.0, "1", "S12"),
]
VENTAS = [("SKU-A", VENTA, 3.0, "V-1"), ("SKU-B", VENTA, 2.0, "V-1")]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    db_path = tmp_path / "inventario.duckdb"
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
                total_detalle DOUBLE, num_documento VARCHAR, cod_clase VARCHAR
            );
            CREATE TABLE silver_dim_producto (
                cod_producto VARCHAR, nombre_producto VARCHAR, presentacion VARCHAR,
                cod_bodega_default VARCHAR, costo_producto DOUBLE,
                costo_ultima_compra DOUBLE, precio_venta_con_iva DOUBLE,
                precio_venta_sin_iva DOUBLE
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
            INSERT INTO silver_dim_bodega VALUES ('01', 'PRINCIPAL', CURRENT_DATE);
            INSERT INTO silver_dim_producto VALUES
                ('SKU-A', 'Kit arrastre', 'UND', '01', 500, 500, 900, 900),
                ('SKU-B', 'Balinera', 'UND', '01', 100, 100, 200, 200);
            """
        )
        con.executemany("INSERT INTO silver_fact_compras VALUES (?, ?, ?, ?, ?, ?)", ENCABEZADOS)
        con.executemany(
            "INSERT INTO silver_fact_compras_detalle VALUES (?, ?, ?, ?, ?, ?)", LINEAS
        )
        con.execute("INSERT INTO silver_fact_ventas VALUES (?, 'V-1', 'S04', 'B')", [VENTA])
        con.executemany(
            "INSERT INTO silver_fact_ventas_detalle VALUES (?, ?, ?, 1000, ?, 'S04')", VENTAS
        )
    return db_path


@pytest.fixture
def repo(db_path: Path) -> DuckDBMetricsRepo:
    close_all_shared_connections()
    yield DuckDBMetricsRepo(db_path=db_path, tenant="motoshop")
    close_all_shared_connections()


def _ejecutar(db_path: Path, sql: str) -> None:
    close_all_shared_connections()
    with duckdb.connect(str(db_path)) as con:
        con.execute(sql)


def _devolver(db_path: Path, sku: str, cantidad: float) -> None:
    _ejecutar(
        db_path,
        f"""
        CREATE TABLE silver_fact_ventas_devoluciones AS
        SELECT '{sku}' AS cod_producto, DATE '{VENTA}' AS business_date,
               CAST({cantidad} AS DOUBLE) AS cantidad
        """,
    )


def _stocks(repo: DuckDBMetricsRepo) -> list[float]:
    """Stock de SKU-B en cada pantalla que lo calcula."""
    overview = {i["cod_producto"]: i for i in repo.get_inventario_overview()["items"]}
    detalle = {i["cod_producto"]: i for i in repo.get_inventory_detail()["items"]}
    # SKU-A aporta 7 unidades al resumen.
    resumen = repo.get_inventory_summary().stock_total - 7
    return [overview["SKU-B"]["stock"], detalle["SKU-B"]["stock_actual"], resumen]


def test_overview_cuenta_solo_compras_reales(repo: DuckDBMetricsRepo) -> None:
    items = {i["cod_producto"]: i for i in repo.get_inventario_overview()["items"]}

    assert items["SKU-A"]["stock"] == 7
    assert items["SKU-A"]["capital_inmovilizado"] == 3500
    # Agotado y con ventas recientes: hay que comprarlo.
    assert items["SKU-B"]["stock"] == 0
    assert items["SKU-B"]["accion"] == "comprar_ya"


def test_overview_ultima_compra_y_proveedor_son_de_una_compra_real(
    repo: DuckDBMetricsRepo,
) -> None:
    for item in repo.get_inventario_overview()["items"]:
        assert item["nombre_proveedor"] == "COEXITO SAS"
        assert item["ultima_compra"] == COMPRA.isoformat()


def test_resumen_usa_stock_y_costo_de_compras_reales(repo: DuckDBMetricsRepo) -> None:
    resumen = repo.get_inventory_summary()

    assert resumen.stock_total == 7
    assert resumen.num_productos == 1
    assert resumen.valor_total == 3500


def test_detalle_y_su_conteo_usan_compras_reales(repo: DuckDBMetricsRepo) -> None:
    con_stock = repo.get_inventory_detail(stock="con_stock")
    todos = {i["cod_producto"]: i for i in repo.get_inventory_detail()["items"]}

    assert con_stock["total"] == 1
    assert [i["cod_producto"] for i in con_stock["items"]] == ["SKU-A"]
    assert todos["SKU-A"]["valor_inventario"] == 3500
    assert todos["SKU-B"]["stock_actual"] == 0


def test_plan_de_compras_pide_lo_agotado_al_proveedor_real(repo: DuckDBMetricsRepo) -> None:
    items = {i.sku: i for i in repo.get_plan_compras().items}

    assert set(items) == {"SKU-B"}
    assert items["SKU-B"].stock_actual == 0
    assert items["SKU-B"].supplier == "COEXITO SAS"


def test_lo_que_devuelve_el_cliente_vuelve_al_stock(
    repo: DuckDBMetricsRepo, db_path: Path
) -> None:
    assert _stocks(repo) == [0, 0, 0]

    _devolver(db_path, "SKU-B", 1)

    assert _stocks(repo) == [1, 1, 1]
    # La demanda de 7 días (2) descuenta la unidad que volvió.
    plan = {i.sku: i for i in repo.get_plan_compras().items}
    assert plan["SKU-B"].stock_actual == 1
    assert plan["SKU-B"].cantidad_a_comprar == 1


def test_una_venta_anulada_no_saca_mercancia_en_ninguna_pantalla(
    repo: DuckDBMetricsRepo, db_path: Path
) -> None:
    _ejecutar(
        db_path,
        f"""
        INSERT INTO silver_fact_ventas VALUES ('{VENTA}', 'V-2', 'S04', 'A');
        INSERT INTO silver_fact_ventas_detalle VALUES
            ('SKU-A', '{VENTA}', 5, 1000, 'V-2', 'S04');
        """,
    )

    overview = {i["cod_producto"]: i for i in repo.get_inventario_overview()["items"]}
    assert overview["SKU-A"]["stock"] == 7
    assert repo.get_inventory_summary().stock_total == 7

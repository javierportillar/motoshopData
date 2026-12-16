"""Listados completos del asistente y decisiones deterministas de archivo.

Cubre los pedidos reales que el modelo resolvía mal (Supabase, sep–dic 2026):
«excel con todos mis productos», «todos mis proveedores», «pasámelos en un
excel», más clientes recurrentes, vendedores y estado del pipeline.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from motoshop_api.llm import tools as tools_module
from motoshop_api.llm.export_queries import is_bare_file_request, parse_dataset_export
from motoshop_api.llm.tools import TOOL_DEFINITIONS, ToolExecutor
from motoshop_api.metrics.repo_duckdb import close_all_shared_connections
from motoshop_api.tenants import get_tenant_config

ALL_NEW = {
    "get_listado_productos", "get_proveedores_resumen", "get_clientes_recurrentes",
    "get_estado_pipeline", "get_vendedor_performance",
}


@pytest.fixture(autouse=True)
def _close_connections():
    yield
    close_all_shared_connections()


def _memory_executor(monkeypatch, tenant: str = "motoshop") -> ToolExecutor:
    connection = duckdb.connect(":memory:")
    monkeypatch.setattr(tools_module, "get_shared_connection", lambda _path: connection)
    executor = ToolExecutor(duckdb_path=":memory:", tenant=tenant)
    executor._get_max_date = lambda: __import__("datetime").date(2026, 12, 10)
    return executor


# ── Listado de productos ──────────────────────────────────────────────────


def _product(code, name, supplier, stock, servicio=False):
    return {
        "cod_producto": code, "nombre": name, "proveedor": supplier,
        "cantidad_actual": stock, "costo_unit": 1000, "precio": 2000,
        "valor_inventario": 5000, "unidades_win": 4, "ultima_venta": "2026-12-01",
        "dias_sin_venta": 9, "ultima_compra": "2026-11-01", "abc": "A",
        "estado": "ok", "es_servicio": servicio,
    }


@pytest.mark.parametrize("tenant,stock_text", [
    ("masvital", "stock del inventario del ERP"),
    ("motoshop", "stock estimado como compras menos ventas"),
])
def test_listado_productos_lists_everything_with_supplier_and_no_cost(
    monkeypatch, tenant, stock_text
) -> None:
    captured = {}

    class FakeRepo:
        def __init__(self, db_path, tenant):
            captured["tenant"] = tenant

        def get_product_analytics(self, **kwargs):
            captured["query"] = kwargs
            return {"items": [
                _product("A1", "Soda Hatsu", "Gaseosas Lux SAS", 5),
                _product(" B2\n", "Ghee", "", 0),
                _product("S1", "Servicio de envío", "", 0, servicio=True),
                _product("C3", "Té verde", "Distriolam", 2),
            ]}

    monkeypatch.setattr("motoshop_api.metrics.repo_duckdb.DuckDBMetricsRepo", FakeRepo)
    executor = _memory_executor(monkeypatch, tenant)

    result = executor.get_listado_productos()

    assert captured["tenant"] == tenant
    # Una sola página con todo: MotoShop tiene ~6.700 productos.
    assert captured["query"]["page_size"] == 20000
    codes = [row["codigo"] for row in result["productos"]]
    assert codes == ["A1", "B2", "C3"]  # sin servicios y con el código limpio
    assert result["productos"][1]["proveedor"] == "Sin compras registradas"
    assert "costo_unitario" not in result["productos"][0]
    assert "valor_inventario" not in result["productos"][0]
    assert stock_text in result["respuesta_fallback"]
    assert result["total_disponible"] == 3 and result["truncado"] is False


def test_listado_productos_warns_about_negative_stock(monkeypatch) -> None:
    class FakeRepo:
        def __init__(self, db_path, tenant):
            pass

        def get_product_analytics(self, **kwargs):
            return {"items": [
                _product("A1", "Casco", "Hero", -2), _product("A2", "Llanta", "Hero", 3),
            ]}

    monkeypatch.setattr("motoshop_api.metrics.repo_duckdb.DuckDBMetricsRepo", FakeRepo)
    result = _memory_executor(monkeypatch).get_listado_productos()

    assert any("1 productos tienen stock negativo" in item for item in result["advertencias"])


def test_listado_productos_filters_supplier_without_accents_and_stock(monkeypatch) -> None:
    class FakeRepo:
        def __init__(self, db_path, tenant):
            pass

        def get_product_analytics(self, **kwargs):
            return {"items": [
                _product("A1", "Soda", "GASEOSAS LUX SAS", 5),
                _product("A2", "Soda limón", "Gaseosas Lux", 0),
                _product("C3", "Té", "Distriolam", 2),
            ]}

    monkeypatch.setattr("motoshop_api.metrics.repo_duckdb.DuckDBMetricsRepo", FakeRepo)
    executor = _memory_executor(monkeypatch)

    result = executor.get_listado_productos(proveedor="gaseosas lúx", solo_con_stock=True)

    assert [row["codigo"] for row in result["productos"]] == ["A1"]
    empty = executor.get_listado_productos(proveedor="no existe")
    assert empty["status"] == "empty"


# ── Proveedores ───────────────────────────────────────────────────────────


def test_proveedores_resumen_returns_all_suppliers_not_top_10(monkeypatch) -> None:
    captured = {}

    class FakeRepo:
        def __init__(self, db_path, tenant):
            pass

        def get_analisis_proveedores(self, start, end):
            captured["range"] = (start, end)
            return {
                "total_compras": 12_000.0,
                "proveedores": [
                    {"nit": str(i), "nombre": f"Proveedor {i}", "num_documentos": 2,
                     "total_compras": 1000.0, "pct_del_total": 8.3, "margen_periodo": 99}
                    for i in range(12)
                ],
            }

    monkeypatch.setattr("motoshop_api.metrics.repo_duckdb.DuckDBMetricsRepo", FakeRepo)
    executor = _memory_executor(monkeypatch)

    result = executor.get_proveedores_resumen()

    assert captured["range"] == ("2025-12-10", "2026-12-10")
    assert result["total_proveedores"] == 12
    assert len(result["proveedores"]) == 12
    assert "margen_periodo" not in result["proveedores"][0]
    assert "12 proveedores" in result["respuesta_fallback"]
    with pytest.raises(ValueError):
        executor.get_proveedores_resumen(date_from="2026-12-01", date_to="2026-01-01")


# ── Clientes recurrentes (DuckDB real) ────────────────────────────────────


def _customers_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE silver_fact_ventas (business_date DATE, cod_clase VARCHAR, "
        "num_documento VARCHAR, nit_cliente VARCHAR, nombre_cliente VARCHAR, "
        "total_factura DOUBLE, estado_documento VARCHAR, nit_vendedor VARCHAR, "
        "nombre_vendedor VARCHAR)"
    )
    con.execute(
        "CREATE TABLE silver_fact_ventas_detalle (business_date DATE, cod_clase VARCHAR, "
        "num_documento VARCHAR, cod_producto VARCHAR, nombre_detalle VARCHAR, "
        "cantidad DOUBLE, total_detalle DOUBLE)"
    )
    con.execute("CREATE TABLE silver_dim_producto (cod_producto VARCHAR, nombre_producto VARCHAR)")
    con.execute(
        "CREATE TABLE gold_mart_ventas_diarias_sku (cod_producto VARCHAR, business_date DATE, "
        "valor_total DOUBLE)"
    )
    con.execute("INSERT INTO gold_mart_ventas_diarias_sku VALUES ('P1', DATE '2026-12-10', 1)")
    rows = [
        ("2026-03-01", "1", "1001", "ACME", 100.0, "B", "V1", "ANA"),
        ("2026-06-01", "2", "1001", "ACME", 200.0, "B", "V1", "ANA"),
        ("2026-12-01", "3", "1001", "ACME", 300.0, "B", "V2", "LUIS"),
        ("2026-12-02", "4", "1002", "TALLER", 100.0, "B", "V2", "LUIS"),
        ("2026-12-03", "5", "222222222", "CONSUMIDOR FINAL", 500.0, "B", "", ""),
        ("2026-12-04", "6", "222222222222", "CONSUMIDOR FINAL", 400.0, "B", "", ""),
        ("2026-12-05", "7", "222222222222", "CONSUMIDOR FINAL", 400.0, "B", "", ""),
        ("2026-12-06", "8", "1003", "ANULADA", 999.0, "A", "V1", "ANA"),
        ("2026-12-07", "9", "1004", "UNO", 50.0, "B", "V3", "EVA"),
        ("2026-12-08", "10", "1005", "DOS", 50.0, "B", "V4", "LIA"),
        ("2026-12-09", "11", "1006", "TRES", 50.0, "B", "V5", "SOL"),
        ("2026-12-09", "12", "1007", "CUATRO", 50.0, "B", "V6", "MAR"),
    ]
    con.executemany(
        "INSERT INTO silver_fact_ventas VALUES (?, 'FV', ?, ?, ?, ?, ?, ?, ?)", rows
    )
    con.close()


def test_clientes_recurrentes_excludes_both_generic_nits_and_cancelled(tmp_path) -> None:
    db = tmp_path / "motoshop_gold.duckdb"
    _customers_db(db)
    executor = ToolExecutor(duckdb_path=str(db), tenant="motoshop")

    result = executor.get_clientes_recurrentes(date_from="2026-01-01", date_to="2026-12-31")

    assert [row["nit"] for row in result["clientes"]] == ["1001"]
    assert result["clientes"][0]["compras"] == 3
    assert result["clientes"][0]["primera_compra"] == "2026-03-01"
    # 500 + 400 + 400 de 2.200 válidas no tienen cliente identificado.
    assert "59.1%" in result["respuesta_fallback"]
    everyone = executor.get_clientes_recurrentes(
        date_from="2026-01-01", date_to="2026-12-31", min_compras=1
    )
    assert "222222222222" not in {row["nit"] for row in everyone["clientes"]}
    assert "1003" not in {row["nit"] for row in everyone["clientes"]}


def test_clientes_recurrentes_warns_when_almost_all_sales_are_anonymous(tmp_path) -> None:
    """MotoShop 2026-12-16: 97,2% de las ventas a consumidor final."""
    db = tmp_path / "motoshop_gold.duckdb"
    _customers_db(db)
    con = duckdb.connect(str(db))
    con.execute(
        "INSERT INTO silver_fact_ventas VALUES "
        "('2026-12-10', 'FV', '99', '222222222', 'CONSUMIDOR FINAL', 50000.0, 'B', '', '')"
    )
    con.close()
    executor = ToolExecutor(duckdb_path=str(db), tenant="motoshop")

    result = executor.get_clientes_recurrentes(date_from="2026-01-01", date_to="2026-12-31")

    assert "casi nadie factura con NIT" in result["respuesta_fallback"]


# ── Vendedores ────────────────────────────────────────────────────────────


def test_vendedor_performance_uses_valid_invoices_and_lists_more_than_five(tmp_path) -> None:
    db = tmp_path / "motoshop_gold.duckdb"
    _customers_db(db)
    executor = ToolExecutor(duckdb_path=str(db), tenant="motoshop")

    result = executor.get_vendedor_performance(period="month")

    by_nit = {row["nit"]: row for row in result["vendedores"]}
    assert len(by_nit) == 6  # 5 vendedores + «sin asignar»; antes el tope era 5
    assert "V1" not in by_nit  # su única factura de diciembre está anulada
    assert by_nit["SIN_ASIGNAR"]["total"] == pytest.approx(1300.0)
    assert result["advertencias"]  # la mayoría de diciembre no tiene vendedor


# ── Pipeline ──────────────────────────────────────────────────────────────


def test_estado_pipeline_reports_last_run_failures_and_cutoffs(monkeypatch) -> None:
    class FakeRuns:
        def __init__(self, tenant):
            pass

        def list_runs(self, limit=10):
            return [
                {"started_at": "2026-12-16 05:00:00", "finished_at": "2026-12-16 05:09:00",
                 "status": "success", "duration_seconds": 540},
                {"started_at": "2026-12-15 05:00:00", "finished_at": None,
                 "status": "failed", "error_message": "MySQL timeout"},
            ]

    monkeypatch.setattr("motoshop_api.pipeline_runs.repo.PipelineRunsRepo", FakeRuns)
    executor = _memory_executor(monkeypatch)
    executor.get_data_freshness = lambda: {
        "por_tabla": {"silver_fact_ventas": "2026-12-15", "silver_fact_compras": "2026-12-14"}
    }

    result = executor.get_estado_pipeline()

    text = result["respuesta_fallback"]
    assert "Última corrida: success" in text
    assert "1 fallaron" in text
    assert "MySQL timeout" in text
    assert "Ventas hasta 2026-12-15" in text


def test_estado_pipeline_flags_history_older_than_the_data(monkeypatch) -> None:
    """MotoShop 2026-12-16: datos al día, historial de corridas parado el 28/11."""

    class FakeRuns:
        def __init__(self, tenant):
            pass

        def list_runs(self, limit=10):
            return [{"started_at": "2026-11-28 12:32:00", "finished_at": "2026-11-28 12:33:00",
                     "status": "success"}]

    monkeypatch.setattr("motoshop_api.pipeline_runs.repo.PipelineRunsRepo", FakeRuns)
    executor = _memory_executor(monkeypatch)
    executor.get_data_freshness = lambda: {
        "por_tabla": {"silver_fact_ventas": "2026-12-16", "silver_fact_compras": "2026-12-11"}
    }

    result = executor.get_estado_pipeline()

    assert result["status"] == "partial"
    assert result["historial_atrasado"] is True
    assert "no se actualiza desde 2026-11-28" in result["respuesta_fallback"]
    assert "Última corrida" not in result["respuesta_fallback"]


def test_estado_pipeline_degrades_when_history_is_unreadable(monkeypatch) -> None:
    def boom(tenant):
        raise OSError("sin archivo")

    monkeypatch.setattr("motoshop_api.pipeline_runs.repo.PipelineRunsRepo", boom)
    executor = _memory_executor(monkeypatch)
    executor.get_data_freshness = lambda: {"por_tabla": {"silver_fact_ventas": "2026-12-15"}}

    result = executor.get_estado_pipeline()

    assert result["status"] == "partial"
    assert "No pude leer el historial" in result["respuesta_fallback"]


# ── Registro y exportación ────────────────────────────────────────────────


def test_new_tools_are_defined_enabled_and_exportable() -> None:
    from motoshop_api.reports.tool_export import TOOL_LABELS

    defined = {item["function"]["name"] for item in TOOL_DEFINITIONS}
    assert defined >= ALL_NEW
    for tenant in ("masvital", "motoshop"):
        enabled = set(get_tenant_config(tenant).agent.enabled_tools)
        assert {"get_listado_productos", "get_proveedores_resumen",
                "get_clientes_recurrentes", "get_estado_pipeline"} <= enabled
    # MasVital casi no registra vendedor en la factura: la tool sigue apagada.
    assert "get_vendedor_performance" not in set(get_tenant_config("masvital").agent.enabled_tools)
    assert set(TOOL_LABELS) >= ALL_NEW


# ── Decisiones de archivo ─────────────────────────────────────────────────


@pytest.mark.parametrize("message,expected", [
    ("pasamelos en un excel", True),
    ("Pásame eso en Excel porfa", True),
    ("lo mismo pero en pdf", True),
    ("dámelo en word", True),
    ("pasamelos segmentados por proveedor en excel", False),
    ("excel con todos mis productos", False),
    ("pasame esa lista de los 96 productos en excel", False),
    ("excel de ventas de hoy", False),
])
def test_bare_file_request(message, expected) -> None:
    assert is_bare_file_request(message) is expected


ENABLED = {
    "get_listado_productos", "get_proveedores_resumen", "get_clientes_recurrentes",
    "get_vendedor_performance",
}


@pytest.mark.parametrize("message,tool", [
    ("pasame un excel con todos mis productos en inventario", "get_listado_productos"),
    ("excel con TODOS LOS PRODUCTOS, nombre, proveedor (tercero) y cantidad disponible",
     "get_listado_productos"),
    ("ahora un excel con todos mis proveedores que he comprado", "get_proveedores_resumen"),
    ("excel de los clientes que compran varias veces", "get_clientes_recurrentes"),
    ("excel con las ventas por vendedor", "get_vendedor_performance"),
    ("excel de ventas de hoy", None),
    ("excel de productos para reponer de hero", None),
])
def test_dataset_export_decision(message, tool) -> None:
    decision = parse_dataset_export(message, ENABLED, sales_cutoff="2026-12-10")
    assert (decision.tool if decision else None) == tool


def test_dataset_export_respects_enabled_tools_and_dates() -> None:
    assert parse_dataset_export("excel con las ventas por vendedor", set()) is None
    decision = parse_dataset_export(
        "excel de clientes recurrentes desde 2025", ENABLED, sales_cutoff="2026-12-10"
    )
    assert decision.args["date_from"] == "2025-01-01"
    assert decision.args["date_to"] == "2026-12-10"
    assert decision.args["min_compras"] == 2
    all_customers = parse_dataset_export("excel de todos los clientes", ENABLED)
    assert all_customers.args["min_compras"] == 1

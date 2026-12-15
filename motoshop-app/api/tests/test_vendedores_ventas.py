"""Ventas en $ por vendedor, por día y por mes (/api/metrics/vendedores-ventas-*).

The daily table must give the same figures as "Vendedores del día" in
Movimientos: live days from MySQL (POS sales without seller are named after
their cashier), older days from silver, net of credit notes.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from motoshop_api.main import app
from motoshop_api.metrics.repo_duckdb import (
    SIN_ASIGNAR,
    DuckDBMetricsRepo,
    close_all_shared_connections,
    seller_sales_matrix,
)

HOY = date(2026, 12, 12)


# ─── seller × period table ──────────────────────────────────────


def test_matrix_orders_sellers_by_sales_and_leaves_unassigned_last():
    rows = [
        {"fecha": "2026-12-01", "nombre_vendedor": SIN_ASIGNAR, "nit_vendedor": "1151970853",
         "total_ventas": 900.0, "num_facturas": 9},
        {"fecha": "2026-12-01", "nombre_vendedor": "JENNY ARMERO", "nit_vendedor": "1085244361",
         "total_ventas": 100.0, "num_facturas": 1},
        {"fecha": "2026-12-02", "nombre_vendedor": "KAROLINA MOSQUERA CABRERA",
         "nit_vendedor": "59312669", "total_ventas": 300.0, "num_facturas": 2},
        {"fecha": "2026-12-02", "nombre_vendedor": "JENNY ARMERO", "nit_vendedor": "1085244361",
         "total_ventas": 50.0, "num_facturas": 1},
        {"fecha": "2026-11-30", "nombre_vendedor": "FUERA DE RANGO", "nit_vendedor": "1",
         "total_ventas": 999.0, "num_facturas": 1},
    ]

    matrix = seller_sales_matrix(rows, ["2026-12-01", "2026-12-02"], lambda f: f[:10])

    assert [v["nombre_vendedor"] for v in matrix["vendedores"]] == [
        "KAROLINA MOSQUERA CABRERA", "JENNY ARMERO", SIN_ASIGNAR,
    ]
    jenny = matrix["vendedores"][1]
    assert jenny["total_ventas"] == 150.0
    assert jenny["num_facturas"] == 2
    assert jenny["porcentaje"] == round(150 / 1350 * 100, 2)
    assert jenny["por_periodo"] == {
        "2026-12-01": {"total_ventas": 100.0, "num_facturas": 1},
        "2026-12-02": {"total_ventas": 50.0, "num_facturas": 1},
    }
    # the company NIT of old POS sales is not a seller's NIT
    assert matrix["vendedores"][2]["nit_vendedor"] is None
    assert matrix["totales"] == {
        "total_ventas": 1350.0,
        "num_facturas": 13,
        "por_periodo": {
            "2026-12-01": {"total_ventas": 1000.0, "num_facturas": 10},
            "2026-12-02": {"total_ventas": 350.0, "num_facturas": 3},
        },
    }


def test_matrix_without_sales_keeps_the_periods():
    matrix = seller_sales_matrix([], ["2026-12-01"], lambda f: f[:10])

    assert matrix["vendedores"] == []
    assert matrix["totales"]["por_periodo"] == {
        "2026-12-01": {"total_ventas": 0.0, "num_facturas": 0},
    }


# ─── DuckDB repo: silver + live window ──────────────────────────


def _create_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute(
            """
            CREATE TABLE silver_fact_ventas (
                num_documento VARCHAR, cod_clase VARCHAR, business_date DATE,
                total_factura DOUBLE, estado_documento VARCHAR,
                nit_vendedor VARCHAR, nombre_vendedor VARCHAR
            );
            INSERT INTO silver_fact_ventas VALUES
                ('10', 'S15', '2026-10-15', 400, 'B', '59312669', 'KAROLINA MOSQUERA CABRERA'),
                ('20', 'S15', '2026-12-01', 100, 'B', '59312669', 'KAROLINA MOSQUERA CABRERA'),
                ('21', 'S15', '2026-12-01', 50, 'B', '', ''),
                ('22', 'S15', '2026-12-01', 70, 'A', '1085244361', 'JENNY ARMERO'),
                ('23', 'S15', '2026-12-09', 30, 'B', '1085244361', 'JENNY ARMERO'),
                ('24', 'S15', '2026-12-12', 999, 'B', '', '')
            """
        )
    finally:
        con.close()


def _repo(tmp_path: Path, monkeypatch, live: dict[str, dict] | None = None) -> DuckDBMetricsRepo:
    close_all_shared_connections()
    path = tmp_path / "ventas.duckdb"
    _create_db(path)
    factory = (lambda: None) if live is not None else None
    repo = DuckDBMetricsRepo(db_path=path, tenant="test-vendedores", mysql_engine_factory=factory)
    if live is not None:
        monkeypatch.setattr(repo, "_fetch_live_day_bundle", lambda day: live.get(day))
    return repo


def _live_bundle() -> dict:
    """Today in MySQL: a POS sale saved without seller (its cashier names it),
    one with the real seller, one from SgHermes without seller."""
    return {
        "headers": [
            {"numfven": "30", "codclas": "S15", "nitvend": "1151970853", "venfven": "",
             "totfven": 200, "fecfven": datetime(2026, 12, 12, 12, 0)},
            {"numfven": "31", "codclas": "S15", "nitvend": "59312669",
             "venfven": "KAROLINA MOSQUERA CABRERA", "totfven": 300,
             "fecfven": datetime(2026, 12, 12, 15, 0)},
            {"numfven": "32", "codclas": "S15", "nitvend": "", "venfven": "",
             "totfven": 40, "fecfven": datetime(2026, 12, 12, 16, 0)},
        ],
        "details": [],
        "payments": [],
        "returns": [
            {"factura_numero": "31", "factura_clase": "S15", "numfven": "5", "codclas": "S16",
             "nota_prefijo": "NC", "total_nota": 25},
        ],
        "cajeros": {("30", "S15"): "karo"},
    }


def test_daily_table_reads_silver_when_mysql_is_not_reachable(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)

    data = repo.get_vendedores_ventas_diarias("2026-12", hoy=HOY)

    assert data["mes"] == "2026-12"
    assert data["periodos"][0] == "2026-12-01"
    assert data["periodos"][-1] == "2026-12-12"  # no future days
    rows = {v["nombre_vendedor"]: v for v in data["vendedores"]}
    assert rows["KAROLINA MOSQUERA CABRERA"]["por_periodo"] == {
        "2026-12-01": {"total_ventas": 100.0, "num_facturas": 1},
    }
    assert rows["JENNY ARMERO"]["total_ventas"] == 30.0  # the annulled invoice does not count
    assert rows[SIN_ASIGNAR]["total_ventas"] == 1049.0
    assert data["totales"]["total_ventas"] == 1179.0


def test_daily_table_takes_live_days_from_mysql_like_movimientos(tmp_path, monkeypatch):
    from motoshop_api.metrics import mysql_live_sales

    monkeypatch.setattr(
        mysql_live_sales, "cashier_label", lambda actor: "KAROLINA MOSQUERA CABRERA"
    )
    repo = _repo(tmp_path, monkeypatch, live={"2026-12-12": _live_bundle()})

    data = repo.get_vendedores_ventas_diarias("2026-12", hoy=HOY)

    rows = {v["nombre_vendedor"]: v for v in data["vendedores"]}
    karo = rows["KAROLINA MOSQUERA CABRERA"]
    # POS sale named after its cashier + her own sale net of its credit note
    assert karo["por_periodo"]["2026-12-12"] == {"total_ventas": 475.0, "num_facturas": 2}
    assert karo["nit_vendedor"] == "59312669"
    # silver's stale row for today is replaced by the live day
    assert rows[SIN_ASIGNAR]["por_periodo"]["2026-12-12"] == {
        "total_ventas": 40.0, "num_facturas": 1,
    }
    # live days MySQL did not answer (12-10, 12-11) and older days stay on silver
    assert rows["JENNY ARMERO"]["por_periodo"] == {
        "2026-12-09": {"total_ventas": 30.0, "num_facturas": 1},
    }


def test_past_month_covers_every_day(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)

    data = repo.get_vendedores_ventas_diarias("2026-11", hoy=HOY)

    assert len(data["periodos"]) == 30
    assert data["vendedores"] == []


def test_monthly_table_groups_the_last_months(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)

    data = repo.get_vendedores_ventas_mensuales(3, hoy=HOY)

    assert data["periodos"] == ["2026-10", "2026-11", "2026-12"]
    assert (data["desde"], data["hasta"]) == ("2026-10", "2026-12")
    karo = next(v for v in data["vendedores"] if v["nombre_vendedor"].startswith("KAROLINA"))
    assert karo["por_periodo"] == {
        "2026-10": {"total_ventas": 400.0, "num_facturas": 1},
        "2026-12": {"total_ventas": 100.0, "num_facturas": 1},
    }
    assert data["totales"]["por_periodo"]["2026-11"] == {"total_ventas": 0.0, "num_facturas": 0}


def test_monthly_table_crosses_the_year(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)

    data = repo.get_vendedores_ventas_mensuales(3, hoy=date(2027, 1, 5))

    assert data["periodos"] == ["2026-11", "2026-12", "2027-01"]


def test_ranking_groups_every_invoice_without_seller_name(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    close_all_shared_connections()
    con = duckdb.connect(str(tmp_path / "ventas.duckdb"))
    try:
        # a POS sale saved before the fix: company NIT, no seller name
        con.execute(
            "INSERT INTO silver_fact_ventas VALUES "
            "('25', 'S15', '2026-12-10', 60, 'B', '1151970853', '')"
        )
    finally:
        con.close()

    items = repo.get_vendedores_summary("month").items

    unassigned = [i for i in items if i.nombre_vendedor == "Sin asignar"]
    assert len(unassigned) == 1
    assert unassigned[0].nit_vendedor == "SIN_ASIGNAR"
    assert unassigned[0].facturas == 3
    assert {i.nit_vendedor for i in items} == {"SIN_ASIGNAR", "59312669", "1085244361"}


# ─── router ─────────────────────────────────────────────────────


@pytest.fixture()
def client():
    return TestClient(app, raise_server_exceptions=False)


def test_endpoints_require_auth(client):
    assert client.get("/api/metrics/vendedores-ventas-diarias").status_code == 401
    assert client.get("/api/metrics/vendedores-ventas-mensuales").status_code == 401


def test_endpoints_answer_the_seller_table(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}

    daily = client.get("/api/metrics/vendedores-ventas-diarias?mes=2026-06", headers=headers)
    monthly = client.get("/api/metrics/vendedores-ventas-mensuales?meses=6", headers=headers)

    assert daily.status_code == 200
    assert daily.json()["mes"] == "2026-06"
    assert set(daily.json()) >= {"periodos", "vendedores", "totales"}
    assert monthly.status_code == 200
    assert set(monthly.json()) >= {"desde", "hasta", "periodos", "vendedores", "totales"}


def test_bad_month_or_range_is_rejected(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}

    assert client.get(
        "/api/metrics/vendedores-ventas-diarias?mes=2026-13", headers=headers
    ).status_code == 422
    assert client.get(
        "/api/metrics/vendedores-ventas-mensuales?meses=0", headers=headers
    ).status_code == 422

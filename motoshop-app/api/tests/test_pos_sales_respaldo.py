"""Facturas del POS desde el respaldo de la nube cuando la PC está apagada.

Render no tiene la MySQL del negocio: antes respondía 503 "Funcionalidad no
disponible en cloud" y la página quedaba vacía aunque el DuckDB que sube la PC
(cada pocos minutos) ya tenía esas facturas.
"""

from __future__ import annotations

import datetime

import duckdb
import pytest
import sqlalchemy.exc
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.pos import router as pos_module
from motoshop_api.erp.pos.respaldo import ventas_del_respaldo
from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

TENANT = "masvital"
DIA = datetime.date(2026, 12, 12)


@pytest.fixture()
def respaldo(tmp_path):
    """DuckDB con las tablas que sube la PC (mismo esquema que el pipeline)."""
    ruta = tmp_path / f"{TENANT}_gold.duckdb"
    con = duckdb.connect(str(ruta))
    con.execute("""
        CREATE TABLE silver_fact_ventas (
            num_documento VARCHAR, cod_clase VARCHAR, prefijo VARCHAR,
            fecha_documento_ts TIMESTAMP, business_date DATE,
            nit_cliente VARCHAR, nombre_cliente VARCHAR,
            nit_vendedor VARCHAR, nombre_vendedor VARCHAR,
            cod_formapago VARCHAR, total_factura DOUBLE, estado_documento VARCHAR
        )""")
    con.execute("""
        CREATE TABLE silver_fact_ventas_detalle (
            num_documento VARCHAR, cod_clase VARCHAR, cod_producto VARCHAR,
            nombre_detalle VARCHAR, cantidad DOUBLE, valor_unitario DOUBLE,
            total_detalle DOUBLE, num_item BIGINT, cod_bodega VARCHAR,
            business_date DATE
        )""")
    con.execute("""
        INSERT INTO silver_fact_ventas VALUES
        ('4858','S15','FVP','2026-12-12 09:15:00','2026-12-12','222222222',
         'CONSUMIDOR FINAL','1151970853','ANA','F01',15000,'B'),
        ('4859','S15','FVP','2026-12-12 19:35:00','2026-12-12','80000001',
         'PEDRO PEREZ','1151970853','ANA','F07',42500.5,'A'),
        ('120','S16','NC','2026-12-12 12:00:00','2026-12-12','222222222',
         'CONSUMIDOR FINAL','1151970853','ANA','F01',-5000,'B'),
        ('4850','S15','FVP','2026-12-11 18:00:00','2026-12-11','222222222',
         'CONSUMIDOR FINAL','1151970853','ANA','F01',9000,'B')
    """)
    con.execute("""
        INSERT INTO silver_fact_ventas_detalle VALUES
        ('4858','S15','1204','CM Natural 360g',1,15000,15000,1,'BD01','2026-12-12'),
        ('4859','S15','2001','Mani a granel',0.25,170002,42500.5,1,'BD01','2026-12-12'),
        ('4860','S15','3003','Chia 500g',2,8000,16000,1,'BD01','2026-12-12'),
        ('120','S16','1204','CM Natural 360g',-1,5000,-5000,1,'BD01','2026-12-12')
    """)
    con.close()
    return ruta


def _consulta(ruta):
    repo = DuckDBMetricsRepo(db_path=ruta, tenant=TENANT)
    return lambda sql, params: repo._query(sql, params or None)


def test_arma_las_facturas_del_dia_con_productos(respaldo) -> None:
    data = ventas_del_respaldo(_consulta(respaldo), DIA, 100, motivo="sin_pc")

    assert data["fecha"] == "2026-12-12"
    assert data["fuente"] == "respaldo"
    assert data["respaldo"]["motivo"] == "sin_pc"
    assert data["respaldo"]["ultima_factura"] == "2026-12-12T19:35"
    documentos = [v["documento"] for v in data["ventas"]]
    # Más reciente primero; la nota S16 y el día anterior no se listan.
    assert documentos[:2] == ["FVP4859", "FVP4858"]
    assert "NC120" not in documentos and "FVP4850" not in documentos

    anulada, vigente = data["ventas"][0], data["ventas"][1]
    assert vigente["hora"] == "09:15"
    assert vigente["cliente"] == "CONSUMIDOR FINAL"
    assert vigente["formapago"] == "Efectivo"
    assert vigente["total"] == "15000.00"
    assert vigente["anulada"] is False
    assert vigente["origen"] is None
    assert vigente["pagos"] == []
    assert vigente["lineas"] == [{
        "numite": 1, "codprod": "1204", "nomdet": "CM Natural 360g",
        "candet": "1", "valuni": "15000.00", "totdet": "15000.00",
        "codbod": "BD01", "codmed": "",
    }]
    assert anulada["anulada"] is True
    assert anulada["formapago"] == "Transferencia Banco"
    assert anulada["total"] == "42500.50"
    assert anulada["lineas"][0]["candet"] == "0.25"


def test_incluye_la_factura_cuyo_encabezado_no_llego(respaldo) -> None:
    data = ventas_del_respaldo(_consulta(respaldo), DIA, 100, motivo="sin_pc")

    sin_encabezado = [v for v in data["ventas"] if v["numfven"] == "4860"]
    assert len(sin_encabezado) == 1
    assert sin_encabezado[0]["total"] == "16000.00"
    assert sin_encabezado[0]["lineas"][0]["codprod"] == "3003"
    assert data["respaldo"]["total_facturas"] == 3


def test_respeta_el_limite(respaldo) -> None:
    data = ventas_del_respaldo(_consulta(respaldo), DIA, 1, motivo="sin_pc")

    assert [v["documento"] for v in data["ventas"]] == ["FVP4859"]
    assert data["respaldo"]["total_facturas"] == 3


def test_dia_sin_facturas_en_el_respaldo(respaldo) -> None:
    data = ventas_del_respaldo(
        _consulta(respaldo), datetime.date(2026, 12, 13), 100, motivo="sin_pc"
    )

    assert data["ventas"] == []
    assert data["respaldo"]["total_facturas"] == 0


# ── Endpoint ────────────────────────────────────────────────────────────────


def _cliente() -> TestClient:
    app = FastAPI()
    app.include_router(pos_module.router, dependencies=[Depends(require_route_module)])
    app.dependency_overrides[get_tenant] = lambda: TENANT
    _tenants_cache.clear()
    tenant = Tenant(
        id=TENANT, nombre="MasVital", r2_object_key="m.duckdb",
        local_db_path="/tmp/m.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache[TENANT] = tenant
    _users_cache.clear()
    _users_cache["javier"] = User(
        username="javier", hashed_password="x", email="j@t.com", role="gerente",
        tenants_allowed=[TENANT], allowed_modules=["pos"], source="supabase",
    )
    token = create_access_token("javier", "gerente", [TENANT])
    return TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Tenant": TENANT})


def _sin_mysql(*_a, **_k):
    raise sqlalchemy.exc.OperationalError("SELECT 1", {}, Exception("Can't connect"))


def test_en_render_responde_con_el_respaldo_sin_tocar_mysql(respaldo, monkeypatch) -> None:
    monkeypatch.setenv("RENDER", "true")
    tocada: list[bool] = []
    monkeypatch.setattr(
        "motoshop_api.db.engine.get_engine", lambda *a, **k: tocada.append(True)
    )
    monkeypatch.setattr(pos_module, "_consulta_del_respaldo", lambda _t: _consulta(respaldo))

    resp = _cliente().get("/api/pos/sales?fecha=2026-12-12")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["fuente"] == "respaldo"
    assert data["respaldo"]["motivo"] == "sin_pc"
    assert [v["documento"] for v in data["ventas"]][:2] == ["FVP4859", "FVP4858"]
    assert tocada == []


def test_en_la_pc_con_mysql_caida_cae_al_respaldo(respaldo, monkeypatch) -> None:
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr("motoshop_api.db.engine.get_engine", _sin_mysql)
    monkeypatch.setattr(pos_module, "_consulta_del_respaldo", lambda _t: _consulta(respaldo))

    resp = _cliente().get("/api/pos/sales?fecha=2026-12-12")

    assert resp.status_code == 200, resp.text
    assert resp.json()["fuente"] == "respaldo"
    assert resp.json()["respaldo"]["motivo"] == "mysql_caida"


def test_si_el_respaldo_tampoco_se_lee_responde_503_claro(monkeypatch) -> None:
    monkeypatch.setenv("RENDER", "true")

    def _roto(_t):
        raise duckdb.CatalogException("Table silver_fact_ventas does not exist")

    monkeypatch.setattr(pos_module, "_consulta_del_respaldo", _roto)

    resp = _cliente().get("/api/pos/sales?fecha=2026-12-12")

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["code"] == "respaldo_no_disponible"
    assert detail["retryable"] is True

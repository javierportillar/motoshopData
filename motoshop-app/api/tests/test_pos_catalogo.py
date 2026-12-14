"""Catálogo del POS para el navegador y búsqueda exacta por código.

- ``GET /api/pos/products/catalog``: todo el catálogo en filas compactas; el
  POS lo guarda y la pistola resuelve el código sin ir a la PC.
- ``GET /api/pos/products/by-code``: igualdad por ``codprod``/``codbar`` (con
  índice), no el ``LIKE '%…%'`` que recorría la tabla en cada lectura.
- Con MySQL caído no se entrega el catálogo de muestra en memoria: el
  navegador no debe guardar productos inventados.

El camino MySQL corre contra SQLite con la misma tabla ``productos``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.users import User
from motoshop_api.config import settings
from motoshop_api.erp.repo import ERPRepository, reset_erp_repo
from motoshop_api.main import app


@pytest.fixture(autouse=True)
def _repo_limpio():
    reset_erp_repo()
    yield


@pytest.fixture()
def client() -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: User(
        username="vendedor1",
        hashed_password="x",
        email="vendedor1@motoshop.local",
        role="vendedor",
        tenants_allowed=["motoshop", "masvital"],
        source="legacy",
        allowed_modules=None,
    )
    c = TestClient(app, raise_server_exceptions=False, headers={"X-Tenant": "motoshop"})
    yield c
    app.dependency_overrides.pop(get_current_user, None)


def test_catalogo_completo_en_filas(client: TestClient) -> None:
    res = client.get("/api/pos/products/catalog")

    assert res.status_code == 200
    cuerpo = res.json()
    assert cuerpo["columnas"] == [
        "sku", "name", "barcode", "price", "stock", "tax_rate", "category"
    ]
    assert cuerpo["total"] == len(cuerpo["filas"]) >= 10
    filas = {f[0]: dict(zip(cuerpo["columnas"], f, strict=True)) for f in cuerpo["filas"]}
    castrol = filas["CAS-ACT-20W50"]
    assert castrol["barcode"] == "7701234567890"
    assert isinstance(castrol["price"], float)


def test_por_codigo_de_barras_codigo_interno_y_desconocido(client: TestClient) -> None:
    por_barras = client.get("/api/pos/products/by-code", params={"code": "7701234567890"})
    por_sku = client.get("/api/pos/products/by-code", params={"code": " cas-act-20w50 "})
    desconocido = client.get("/api/pos/products/by-code", params={"code": "000000"})

    assert por_barras.status_code == 200
    assert por_barras.json()["producto"]["sku"] == "CAS-ACT-20W50"
    assert por_sku.json()["producto"]["sku"] == "CAS-ACT-20W50"
    assert desconocido.json() == {"producto": None}
    assert client.get("/api/pos/products/by-code", params={"code": ""}).status_code == 422


# ─── Camino MySQL (SQLite con la tabla de SgHermes) ─────────────────


@pytest.fixture()
def mysql_falso(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE productos (codprod TEXT PRIMARY KEY, nomprod TEXT, codbar TEXT,"
                " codmed TEXT, codlin1 TEXT, pvsini REAL, pvconi REAL, exiprod REAL, impinvi REAL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO productos VALUES"
                " ('G01', 'GEIKO 20W50', '7700001', 'UND', 'LUB', 12900, NULL, 4, 19),"
                " ('A02', 'ACEITE 2T', 'G01', 'UND', 'LUB', 8000, NULL, 2, 19),"
                " ('B03', 'BUJIA', '', 'UND', 'ELE', NULL, 5000, 0, 19)"
            )
        )
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr("motoshop_api.db.engine.get_engine", lambda: engine)
    # Sin respaldo DuckDB: si MySQL falla no hay de dónde más leer.
    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb._make_db_path", lambda _t: tmp_path / "no-existe.duckdb"
    )
    return engine


def test_mysql_catalogo_ordenado_por_nombre(mysql_falso) -> None:
    productos, fuente = ERPRepository().catalog_products("motoshop")

    assert fuente == "mysql"
    assert [p.sku for p in productos] == ["A02", "B03", "G01"]
    bujia = productos[1]
    assert bujia.barcode == "B03"  # sin codbar, el código interno hace de barras
    assert bujia.price == 5000  # pvsini nulo → pvconi


def test_mysql_codigo_interno_gana_al_de_barras(mysql_falso) -> None:
    repo = ERPRepository()

    # "G01" es el codprod de GEIKO y el codbar de ACEITE 2T.
    assert repo.find_product_by_code("motoshop", "G01").name == "GEIKO 20W50"
    assert repo.find_product_by_code("motoshop", "7700001").sku == "G01"
    assert repo.find_product_by_code("motoshop", "999") is None


def test_sin_mysql_ni_respaldo_no_entrega_productos_de_muestra(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _caido():
        raise RuntimeError("MySQL apagado")

    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr("motoshop_api.db.engine.get_engine", _caido)
    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb._make_db_path", lambda _t: tmp_path / "no-existe.duckdb"
    )
    repo = ERPRepository()

    assert repo.catalog_products("motoshop") == ([], "sin_datos")
    assert repo.find_product_by_code("motoshop", "7701234567890") is None

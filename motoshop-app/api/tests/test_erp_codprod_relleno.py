"""Códigos de producto con saltos de línea en los bordes: Maestros y POS.

Medido el 2026-12-14 en producción: MotoShop tiene 14 códigos como
``"\\n28GM003"`` (salto al inicio) y 1 con salto al final; MasVital tiene 16 como
``"7707322030250\\n"``. Las pantallas muestran el código recortado, y con
igualdad exacta:

- ``GET /api/erp/productos/28GM003`` (Maestros) respondía 404 y el PATCH no
  podía editar el producto;
- ``GET /api/pos/products/by-code?code=28GM003`` respondía ``producto: null``.

Además ``RealProductosRepo.get`` leía unidades, barras y precios con la
conexión ya cerrada (``ResourceClosedError`` en SQLAlchemy 2): el detalle de
CUALQUIER producto existente fallaba.

El camino MySQL corre contra SQLite (tiene ``REPLACE`` y ``TRIM``), con las
mismas tablas de SgHermes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from motoshop_api.config import settings
from motoshop_api.erp.common.codprod import clave_en_memoria, unica_coincidencia
from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.journal import FakeJournalRepo
from motoshop_api.erp.masters.repo import (
    FakeMastersStore,
    FakeProductosRepo,
    RealProductosRepo,
)
from motoshop_api.erp.masters.schemas import ProductUpdate
from motoshop_api.erp.repo import ERPRepository, reset_erp_repo

INICIO = "\n28GM003"
FINAL = "7707322030250\n"
MEDIO = "HD-576\n10110121"


@pytest.fixture()
def mysql_falso(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE productos (codprod TEXT PRIMARY KEY, nomprod TEXT, codbar TEXT,"
                " codmed TEXT, valmed TEXT, codlin1 TEXT, actprod TEXT, stockmin REAL,"
                " stockmax REAL, desprod TEXT, pvsini REAL, pvconi REAL, pvtipo TEXT,"
                " exiprod REAL, impinvi REAL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE produndmeds (codprod TEXT, codmed TEXT, divmul TEXT,"
                " facumed REAL, pventa REAL, tipovc TEXT)"
            )
        )
        conn.execute(text("CREATE TABLE prodcodbars (codprod TEXT, codbar TEXT)"))
        conn.execute(
            text(
                "CREATE TABLE preciosxpro (codprod TEXT, codlis TEXT, pvtipo TEXT,"
                " venprod REAL, veniva REAL, porutil REAL, actupr TEXT)"
            )
        )
        # impinvi es char(2) 'SI'/'NO' en SgHermes, no una tasa.
        for codprod, nombre, impinvi in (
            (INICIO, "GUARDABARRO MONOBRAZO", "NO"),
            (FINAL, "CEREAL PUFF NATURAL x 70g", "NO"),
            (MEDIO, "LLANTA HD-576", "SI"),
            ("SOFIA0016", "ROSQUITAS INTEGRALES 40 GR", ""),
        ):
            conn.execute(
                text(
                    "INSERT INTO productos VALUES (:c, :n, '', '001', '1', 'L01', 'A',"
                    " 0, 0, '', 14200, NULL, '1', 8, :i)"
                ),
                {"c": codprod, "n": nombre, "i": impinvi},
            )
            conn.execute(
                text("INSERT INTO produndmeds VALUES (:c, '001', 'M', 1, 14200, 'V')"),
                {"c": codprod},
            )
            conn.execute(
                text("INSERT INTO preciosxpro VALUES (:c, 'L01', '1', 14200, 14200, 0, 'S')"),
                {"c": codprod},
            )
        conn.execute(text("INSERT INTO prodcodbars VALUES (:c, '7700001')"), {"c": INICIO})
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr("motoshop_api.db.engine.get_engine", lambda: engine)
    monkeypatch.setattr("motoshop_api.db.engine.get_erp_engine", lambda: engine)
    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb._make_db_path", lambda _t: tmp_path / "no-existe.duckdb"
    )
    reset_erp_repo()
    yield engine
    reset_erp_repo()


def _fila(engine, codprod: str) -> dict | None:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT * FROM productos WHERE codprod = :c"), {"c": codprod}
        ).fetchone()
    return dict(row._mapping) if row is not None else None


# ─── Helpers comunes ───────────────────────────────────────────────


def test_dos_variantes_del_mismo_codigo_no_se_adivinan():
    filas = [{"codprod": "X\n"}, {"codprod": "X\r\n"}]

    assert unica_coincidencia("X", filas) is None
    assert unica_coincidencia("X", filas[:1]) == {"codprod": "X\n"}
    assert clave_en_memoria({"X\n": {}, "\nX": {}}, "X") is None
    assert clave_en_memoria({"X\n": {}}, "X") == "X\n"
    assert clave_en_memoria({"X": {}, "X\n": {}}, "X") == "X", "el exacto gana"


# ─── POS: búsqueda por código ──────────────────────────────────────


def test_por_codigo_encuentra_el_salto_al_inicio_y_al_final(mysql_falso):
    repo = ERPRepository()

    inicio = repo.find_product_by_code("motoshop", "28GM003")
    final = repo.find_product_by_code("masvital", "7707322030250")

    assert inicio is not None and inicio.sku == "28GM003"
    assert inicio.name == "GUARDABARRO MONOBRAZO"
    assert final is not None and final.sku == "7707322030250"


def test_impinvi_si_no_no_tumba_la_lectura_en_vivo_del_pos(mysql_falso):
    """``Decimal('NO')`` hacía caer by-code a ``null`` y la búsqueda al catálogo de muestra."""
    repo = ERPRepository()

    exacto = repo.find_product_by_code("motoshop", MEDIO)
    encontrados = repo.search_products(tenant_id="motoshop", q="GUARDABARRO", limit=10)

    assert exacto is not None and exacto.tax_rate == 19
    assert [p.sku for p in encontrados] == ["28GM003"], "MySQL en vivo, no la muestra"
    assert all(p.sku != "CAS-ACT-20W50" for p in repo.search_products(
        tenant_id="motoshop", q="", limit=50
    ))


def test_por_codigo_no_inventa_coincidencias(mysql_falso):
    repo = ERPRepository()

    # Salto en medio: el POS lo conserva; sin él es otro código.
    assert repo.find_product_by_code("motoshop", "HD-57610110121") is None
    assert repo.find_product_by_code("motoshop", "NO-EXISTE") is None
    assert repo.find_product_by_code("masvital", "SOFIA0016").sku == "SOFIA0016"


# ─── Maestros: detalle y edición ───────────────────────────────────


def _repo_real() -> RealProductosRepo:
    return RealProductosRepo(journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo())


def test_detalle_de_un_producto_normal_no_usa_la_conexion_cerrada(mysql_falso):
    producto = _repo_real().get("SOFIA0016")

    assert producto is not None
    assert producto["nomprod"] == "ROSQUITAS INTEGRALES 40 GR"
    assert [u["codmed"] for u in producto["units"]] == ["001"]
    assert len(producto["prices"]) == 1


def test_detalle_con_el_codigo_recortado_devuelve_la_clave_real(mysql_falso):
    producto = _repo_real().get("28GM003")

    assert producto is not None
    assert producto["codprod"] == INICIO
    assert [b["codbar"] for b in producto["barcodes"]] == ["7700001"]
    assert [u["codprod"] for u in producto["units"]] == [INICIO]
    assert _repo_real().get("7707322030250")["codprod"] == FINAL


def test_edicion_con_el_codigo_recortado_toca_la_fila_real(mysql_falso):
    _repo_real().update(
        "28GM003",
        ProductUpdate(nomprod="GUARDABARRO MONOBRAZO PULSAR"),
        tenant="motoshop",
        empresa="E01",
        actor="gerente1",
        request_id="r-relleno",
    )

    assert _fila(mysql_falso, INICIO)["nomprod"] == "GUARDABARRO MONOBRAZO PULSAR"
    assert _fila(mysql_falso, "28GM003") is None, "no se crea un gemelo sin el salto"


def test_detalle_inexistente_sigue_en_404(mysql_falso):
    assert _repo_real().get("NO-EXISTE") is None


# ─── Gemelo en memoria (pruebas herméticas) ────────────────────────


def test_gemelo_en_memoria_lee_y_edita_con_la_clave_real():
    store = FakeMastersStore()
    store.productos[INICIO] = {"codprod": INICIO, "nomprod": "GUARDABARRO", "actprod": "A"}
    store.produktdmeds.append({"codprod": INICIO, "codmed": "001"})
    repo = FakeProductosRepo(
        store, journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo()
    )

    assert repo.get("28GM003")["units"] == [{"codprod": INICIO, "codmed": "001"}]
    repo.update(
        "28GM003",
        ProductUpdate(nomprod="GUARDABARRO NUEVO"),
        tenant="motoshop",
        empresa="E01",
        actor="gerente1",
        request_id="r-fake",
    )
    assert store.productos[INICIO]["nomprod"] == "GUARDABARRO NUEVO"
    assert "28GM003" not in store.productos
    assert repo.get("NO-EXISTE") is None

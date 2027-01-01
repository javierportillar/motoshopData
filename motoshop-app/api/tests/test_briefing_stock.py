"""El briefing lista lo agotado y lo que se va a agotar con el stock de SgHermes."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

from motoshop_api.llm import router as llm_router
from motoshop_api.llm.briefing import BriefingGenerator
from motoshop_api.llm.briefing_stock import StockBriefing, consultar_stock, texto_stock

HOY = date(2026, 12, 31)
#: Tres ventas en meses distintos: se vende al menos una vez al mes.
DIAS = (HOY - timedelta(days=70), HOY - timedelta(days=40), HOY - timedelta(days=5))


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    _crear_tablas(con)
    yield con
    con.close()


def _crear_tablas(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("""
        CREATE TABLE silver_dim_producto (
            cod_producto VARCHAR, nombre_producto VARCHAR, presentacion VARCHAR,
            existencia DOUBLE, snapshot_date DATE
        );
        CREATE TABLE gold_mart_ventas_diarias_sku (
            business_date DATE, cod_producto VARCHAR, nom_producto VARCHAR,
            cantidad_total DOUBLE, valor_total DOUBLE, num_facturas BIGINT
        );
        CREATE TABLE gold_mart_rotacion_abc (
            business_month VARCHAR, cod_producto VARCHAR, valor_total DOUBLE
        );
        CREATE TABLE silver_fact_compras (
            business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
            nit_proveedor VARCHAR, nombre_proveedor VARCHAR, estado_documento VARCHAR
        );
        CREATE TABLE silver_fact_compras_detalle (
            business_date DATE, num_documento VARCHAR, cod_clase VARCHAR, cod_producto VARCHAR
        );
        INSERT INTO silver_fact_compras VALUES ('2026-01-10', '1', 'S18', '900', 'PROV', 'B');
    """)


def _producto(
    con: duckdb.DuckDBPyConnection,
    sku: str,
    existencia: float,
    *,
    nombre: str | None = None,
    unidad: str = "UND",
    comprado: bool = True,
    ventas: tuple[tuple[date, float], ...] = tuple((d, 1) for d in DIAS),
    precio: float = 1000,
) -> None:
    con.execute(
        "INSERT INTO silver_dim_producto VALUES (?, ?, ?, ?, ?)",
        [sku, nombre or f"Producto {sku}", unidad, existencia, HOY],
    )
    if comprado:
        con.execute(
            "INSERT INTO silver_fact_compras_detalle VALUES ('2026-01-10', '1', 'S18', ?)", [sku]
        )
    for dia, cantidad in ventas:
        _vender(con, sku, dia, cantidad, precio)


def _vender(
    con: duckdb.DuckDBPyConnection, sku: str, dia: date, cantidad: float, precio: float = 1000
) -> None:
    con.execute(
        "INSERT INTO gold_mart_ventas_diarias_sku VALUES (?, ?, '', ?, ?, 1)",
        [dia, sku, cantidad, cantidad * precio],
    )


def _leer_sghermes(con: duckdb.DuckDBPyConnection) -> None:
    """La carga completa: la tabla mensual se rehace junto con la existencia."""
    con.execute("DELETE FROM gold_mart_rotacion_abc")
    con.execute("""
        INSERT INTO gold_mart_rotacion_abc
        SELECT STRFTIME(business_date, '%Y-%m-01'), cod_producto, SUM(valor_total)
        FROM gold_mart_ventas_diarias_sku GROUP BY 1, 2
    """)


def _skus(productos: list) -> list[str]:
    return [p.sku for p in productos]


def test_separa_agotados_por_agotarse_y_con_stock_suficiente(con) -> None:
    _producto(con, "AGOTADO", 0)
    _producto(con, "POCO", 1, ventas=tuple((d, 3) for d in DIAS))  # 9 en 90 días: 10 días
    _producto(con, "JUSTO", 21, ventas=tuple((d, 30) for d in DIAS))  # cubre 21 días
    _producto(con, "SIN-VENTAS", 0, ventas=())
    _leer_sghermes(con)

    stock = consultar_stock(con, HOY)

    assert _skus(stock.agotados) == ["AGOTADO"]
    assert _skus(stock.por_agotarse) == ["POCO"]
    assert stock.por_agotarse[0].dias_restantes == 10
    assert stock.dia_lectura == HOY


def test_orden_primero_lo_que_mas_vende_y_lo_que_antes_se_acaba(con) -> None:
    _producto(con, "BARATO", 0, precio=10)
    _producto(con, "CARO", 0, precio=9000)
    _producto(con, "DIEZ-DIAS", 1, ventas=tuple((d, 3) for d in DIAS))
    _producto(con, "TRES-DIAS", 1, ventas=tuple((d, 10) for d in DIAS))
    _leer_sghermes(con)

    stock = consultar_stock(con, HOY)

    assert _skus(stock.agotados) == ["CARO", "BARATO"]
    assert _skus(stock.por_agotarse) == ["TRES-DIAS", "DIEZ-DIAS"]


def test_lo_que_se_vende_rara_vez_solo_se_cuenta(con) -> None:
    _producto(con, "RARO", 0, ventas=((DIAS[0], 1), (DIAS[1], 1)))
    _producto(con, "VIEJO", 0, ventas=((HOY - timedelta(days=90), 5),))
    _leer_sghermes(con)

    stock = consultar_stock(con, HOY)

    assert stock.agotados == []
    assert stock.venta_ocasional == 1
    assert "Aparte, 1 agotados" in texto_stock(stock)


def test_descuenta_solo_lo_vendido_despues_de_leer_sghermes(con) -> None:
    _producto(con, "ULTIMO", 1)
    _producto(con, "YA-LEIDO", 1, ventas=(*((d, 1) for d in DIAS), (HOY, 30)))
    _producto(con, "PARTE", 7, ventas=(*((d, 10) for d in DIAS), (HOY, 2)))
    _leer_sghermes(con)
    _vender(con, "ULTIMO", HOY, 1)
    _vender(con, "PARTE", HOY, 1, precio=1010)

    stock = consultar_stock(con, HOY)

    assert _skus(stock.agotados) == ["ULTIMO"]
    assert {p.sku: p.stock for p in stock.por_agotarse} == {"YA-LEIDO": 1, "PARTE": 6}


def test_lectura_vieja_descuenta_las_ventas_de_los_dias_y_meses_siguientes(con) -> None:
    _producto(con, "SKU", 5)
    _leer_sghermes(con)
    _vender(con, "SKU", HOY + timedelta(days=1), 2)
    _vender(con, "SKU", HOY + timedelta(days=2), 3)

    stock = consultar_stock(con, HOY + timedelta(days=2))

    assert _skus(stock.agotados) == ["SKU"]
    assert "STOCK según SgHermes (31 dic)" in texto_stock(stock)


def test_sin_compras_registradas_no_se_reporta_como_agotado(con) -> None:
    _producto(con, "GEIKO", -148096, nombre="PRODUCTOS GEIKO", comprado=False)
    _producto(con, "MANO", 0, nombre="Servicio técnico", comprado=False)
    _producto(con, "ENTRADA-MANUAL", 1, comprado=False, ventas=tuple((d, 5) for d in DIAS))
    _leer_sghermes(con)

    stock = consultar_stock(con, HOY)

    assert stock.agotados == []
    assert stock.sin_control == ["PRODUCTOS GEIKO"]
    assert _skus(stock.por_agotarse) == ["ENTRADA-MANUAL"]


def test_codigo_con_salto_de_linea_oculto_es_el_mismo_producto(con) -> None:
    _producto(con, "ABC\n", 0)
    _producto(con, "ABC", 50, ventas=())
    _leer_sghermes(con)

    stock = consultar_stock(con, HOY)

    assert stock.agotados == []
    assert stock.por_agotarse == []


def test_texto_dice_cuanto_queda_y_cuanto_alcanza(con) -> None:
    _producto(con, "A", 0, nombre="KIT\nCILINDRO")
    _producto(con, "N", -4)
    _producto(con, "U", 1, ventas=tuple((d, 3) for d in DIAS))
    _producto(con, "G", 1250.5, unidad="GRAMO", ventas=tuple((d, 15000) for d in DIAS))
    _leer_sghermes(con)

    lineas = texto_stock(consultar_stock(con, HOY)).split("\n")

    assert "🔴 AGOTADOS (2)" in lineas
    assert "• KIT CILINDRO (A): vendió 3 u, última 26 dic" in lineas
    assert (
        "• Producto N (N): vendió 3 u, última 26 dic. SgHermes marca -4 u, revisar entradas"
        in lineas
    )
    assert "🟡 POR AGOTARSE, menos de 21 días (2)" in lineas
    assert "• Producto U (U): queda 1 u, alcanza para 10 días (vendió 9 u)" in lineas
    assert (
        "• Producto G (G): quedan 1.250,5 g, alcanza para 2 días (vendió 45.000 g)" in lineas
    )


def test_sin_faltantes_lo_dice() -> None:
    assert "Ninguno está agotado" in texto_stock(StockBriefing(dia_lectura=HOY))


def test_la_lista_va_debajo_y_el_llm_solo_recibe_los_totales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "motoshop.duckdb"
    con = duckdb.connect(str(db_path))
    _crear_tablas(con)
    con.execute("""
        CREATE TABLE gold_mart_productos_dormidos (
            cod_producto VARCHAR, nom_producto VARCHAR, dias_sin_venta INTEGER
        );
        CREATE TABLE silver_fact_ventas (
            business_date DATE, cod_clase VARCHAR, num_documento VARCHAR,
            estado_documento VARCHAR, nit_vendedor VARCHAR, nombre_vendedor VARCHAR,
            total_factura DOUBLE
        );
        INSERT INTO silver_fact_ventas VALUES ('2026-12-26', 'S04', '1', 'B', '1', 'Ana', 1000);
    """)
    _producto(con, "AGOTADO", 0)
    _leer_sghermes(con)
    con.close()
    recibido: dict = {}

    def generate(_self: BriefingGenerator, context: dict) -> dict:
        recibido.update(context)
        return {"briefing_text": "Buen día, gerente."}

    monkeypatch.setattr(llm_router, "_get_db_path", lambda _tenant: str(db_path))
    monkeypatch.setattr(BriefingGenerator, "generate", generate)

    texto = llm_router._generate_briefing("motoshop")["briefing_text"]

    assert texto.startswith("Buen día, gerente.\n\n📦 STOCK según SgHermes (31 dic)\n")
    assert "Producto AGOTADO" in texto
    assert recibido["stock"] == {"agotados_que_se_venden": 1, "por_agotarse": 0}


class TestTelegram:
    @pytest.fixture
    def enviados(self, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
        enviados: list[dict] = []

        class Respuesta:
            status_code = 200

            def json(self) -> dict:
                return {"ok": True, "result": {"message_id": len(enviados)}}

        monkeypatch.setattr(llm_router, "TELEGRAM_TOKEN", "test-token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID_MOTOSHOP", "chat")
        monkeypatch.setattr(
            llm_router.httpx, "post",
            lambda _url, **kwargs: enviados.append(kwargs["json"]) or Respuesta(),
        )
        return enviados

    def test_un_texto_largo_sale_en_varios_mensajes_sin_perder_lineas(
        self, enviados: list[dict]
    ) -> None:
        texto = "\n".join(f"• 🔴 Producto {n} " + "x" * 80 for n in range(150))

        assert llm_router._send_telegram(texto, "motoshop") == 1

        partes = [e["text"] for e in enviados]
        assert len(partes) > 1
        assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in partes)
        assert "\n".join(partes) == texto

    def test_un_nombre_con_simbolos_html_no_rompe_el_envio(self, enviados: list[dict]) -> None:
        llm_router._send_telegram("Tornillo <6mm & tuerca", "motoshop")

        assert enviados[0]["text"] == "Tornillo <6mm & tuerca"
        assert "parse_mode" not in enviados[0]

    def test_una_linea_mas_larga_que_un_mensaje_tambien_se_parte(self) -> None:
        partes = llm_router._partir_mensaje("inicio\n" + "x" * 9000 + "\nfin")

        assert all(len(p) <= 4000 for p in partes)
        assert "".join(partes).replace("\n", "") == "inicio" + "x" * 9000 + "fin"

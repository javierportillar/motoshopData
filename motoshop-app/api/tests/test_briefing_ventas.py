"""El briefing cuenta facturas, no productos por factura."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from motoshop_api.llm.briefing import BriefingGenerator

TABLAS = """
    CREATE TABLE gold_mart_ventas_diarias_sku (
        business_date DATE, cod_producto VARCHAR, nom_producto VARCHAR,
        cantidad_total DOUBLE, valor_total DOUBLE, num_facturas BIGINT
    );
    CREATE TABLE gold_mart_productos_dormidos (
        cod_producto VARCHAR, nom_producto VARCHAR, dias_sin_venta INTEGER
    );
    CREATE TABLE silver_fact_ventas (
        business_date DATE, cod_clase VARCHAR, num_documento VARCHAR,
        estado_documento VARCHAR, nit_vendedor VARCHAR, nombre_vendedor VARCHAR,
        total_factura DOUBLE
    );
    -- Dos facturas el 31: la 1 lleva tres productos y la 2 uno de ellos.
    INSERT INTO gold_mart_ventas_diarias_sku VALUES
        ('2026-12-31', 'A', 'Aceite', 2, 200, 2),
        ('2026-12-31', 'B', 'Bujía', 1, 100, 1),
        ('2026-12-31', 'C', 'Cadena', 1, 100, 1);
    INSERT INTO silver_fact_ventas VALUES
        ('2026-12-31', 'S04', '1', 'B', '10', 'Ana', 300),
        ('2026-12-31', 'S04', '2', 'B', '20', 'Luis', 100),
        ('2026-12-31', 'S04', '3', 'A', '20', 'Luis', 9000),
        ('2026-12-30', 'S04', '4', 'B', '10', 'Ana', 800),
        ('2026-12-24', 'S04', '5', 'B', '10', 'Ana', 200);
"""

DEVOLUCION = """
    CREATE TABLE silver_fact_ventas_devoluciones (
        num_documento VARCHAR, cod_clase VARCHAR, nota_num_documento VARCHAR,
        nota_cod_clase VARCHAR, nota_prefijo VARCHAR, total_nota DOUBLE
    );
    INSERT INTO silver_fact_ventas_devoluciones VALUES ('1', 'S04', '7', 'S16', 'NC', 100);
"""


def _contexto(tmp_path: Path, sql: str) -> dict:
    db_path = tmp_path / "briefing.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(sql)
    generador = BriefingGenerator(duckdb_path=str(db_path), tenant="motoshop")
    try:
        return generador.build_context()
    finally:
        generador.close()


@pytest.fixture
def contexto(tmp_path: Path) -> dict:
    return _contexto(tmp_path, TABLAS)


def test_una_factura_con_varios_productos_cuenta_una_vez(contexto: dict) -> None:
    assert contexto["facturas_ayer"] == 2
    assert contexto["ventas_ayer"] == 400
    assert contexto["ticket_promedio_ayer"] == 200


def test_compara_con_el_dia_anterior_y_la_semana_pasada(contexto: dict) -> None:
    assert contexto["ventas_anteayer"] == 800
    assert contexto["ventas_vs_anteayer_pct"] == -50
    assert contexto["ventas_vs_semana_pasada_pct"] == 100


def test_la_factura_anulada_no_suma_al_vendedor(contexto: dict) -> None:
    assert contexto["vendedor_top"] == {"nombre": "Ana", "facturas": 1, "total": 300}


def test_resta_lo_devuelto(tmp_path: Path) -> None:
    contexto = _contexto(tmp_path, TABLAS + DEVOLUCION)

    assert contexto["ventas_ayer"] == 300
    assert contexto["facturas_ayer"] == 2

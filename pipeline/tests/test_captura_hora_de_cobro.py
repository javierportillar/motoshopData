"""Una venta que quedó pendiente entra con una hora anterior a la última capturada.

La captura comparaba sólo contra la hora más alta de silver: esa factura no
llegaba a la nube hasta la carga completa de la madrugada.
"""

from __future__ import annotations

from datetime import datetime

import duckdb

from scripts import capture_new_sales as captura


class _Cursor:
    """MySQL de mentira: aplica el ``fecfven >= %s`` de la consulta."""

    def __init__(self, filas: list[tuple[str, datetime]]) -> None:
        self.filas = filas
        self.description = [("numfven",), ("codclas",), ("fecfven",)]

    def execute(self, sql: str, params: list[str]) -> None:
        assert "fecfven >= %s" in sql
        self.desde = datetime.fromisoformat(params[0])

    def fetchall(self) -> list[tuple]:
        return [(n, "FVP ", f) for n, f in self.filas if f >= self.desde]


def _silver(*filas: tuple[str, str]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE silver_fact_ventas (num_documento VARCHAR, cod_clase VARCHAR,"
        " fecha_documento_ts TIMESTAMP, business_date DATE)"
    )
    for numero, ts in filas:
        con.execute("INSERT INTO silver_fact_ventas VALUES (?, 'FVP', ?, ?)", [numero, ts, ts[:10]])
    return con


def _capturar(con: duckdb.DuckDBPyConnection, cursor: _Cursor) -> list[str]:
    desde = str(captura._get_max_silver_ts(con))
    return [
        h["numfven"].strip()
        for h in captura._solo_las_que_faltan(con, captura._fetch_new_headers(cursor, desde))
    ]


def test_captura_la_que_entro_con_hora_anterior_sin_repetir_las_demas() -> None:
    con = _silver(("99", "2026-12-20 17:00:00"), ("101", "2026-12-21 18:54:00"))
    cursor = _Cursor(
        [
            ("99", datetime(2026, 12, 20, 17, 0)),
            ("101", datetime(2026, 12, 21, 18, 54)),
            ("102", datetime(2026, 12, 21, 16, 50)),  # pendiente enviada a las 18:56
            ("103", datetime(2026, 12, 21, 19, 5)),
        ]
    )
    assert _capturar(con, cursor) == ["102", "103"]


def test_sin_ventas_nuevas_no_devuelve_nada() -> None:
    con = _silver(("101", "2026-12-21 18:54:00"))
    assert _capturar(con, _Cursor([("101", datetime(2026, 12, 21, 18, 54))])) == []


def test_con_silver_vacio_las_trae_todas() -> None:
    assert _capturar(_silver(), _Cursor([("1", datetime(2026, 12, 21, 8, 0))])) == ["1"]

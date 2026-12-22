"""La página Pipeline: una fila por carga, con lo que llegó nuevo y el envío."""

from __future__ import annotations

from datetime import datetime, timedelta

import duckdb
import pytest

from motoshop_api.pipeline_runs.actividad import armar_actividad

INICIO = datetime(2026, 12, 21, 19, 0)


class _Historial:
    def __init__(self) -> None:
        self.con = duckdb.connect()
        self.con.execute(
            "CREATE TABLE app_pipeline_runs (id INTEGER, pipeline_name VARCHAR, started_at TIMESTAMP,"
            " finished_at TIMESTAMP, status VARCHAR, duration_seconds INTEGER, rows_processed INTEGER,"
            " triggered_by VARCHAR, error_message VARCHAR)"
        )
        self.con.execute(
            "CREATE TABLE app_pipeline_steps (id INTEGER, run_id INTEGER, step_order TINYINT,"
            " step_name VARCHAR, started_at TIMESTAMP, finished_at TIMESTAMP, status VARCHAR,"
            " duration_seconds INTEGER, rows_processed INTEGER, log_excerpt VARCHAR, error_message VARCHAR)"
        )
        self.con.execute(
            "CREATE TABLE app_pipeline_table_stats (run_id INTEGER, layer VARCHAR, table_name VARCHAR,"
            " row_count BIGINT, max_date VARCHAR)"
        )
        self.id = 0

    def corrida(self, minuto: float, nombre="run_all", origen="scheduled", estado="success",
                dura: float | None = 5, filas=None, error=None) -> int:
        self.id += 1
        inicio = INICIO + timedelta(minutes=minuto)
        fin = None if dura is None else inicio + timedelta(minutes=dura)
        self.con.execute(
            "INSERT INTO app_pipeline_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [self.id, nombre, inicio, fin, estado, None if dura is None else int(dura * 60),
             filas, origen, error],
        )
        return self.id

    def completa(self, minuto: float, ventas: int, lineas: int, **kw) -> int:
        """Las dos filas que deja cada actualización de MasVital."""
        tarea = self.corrida(minuto, **kw)
        conteo = self.corrida(minuto + 0.1, origen="table-stats", dura=4, filas=35_000)
        self.conteo(conteo, "silver_fact_ventas", ventas, "2026-12-21")
        self.conteo(conteo, "silver_fact_ventas_detalle", lineas, "2026-12-21")
        return tarea

    def captura(self, minuto: float, estado="success", filas=0, error=None) -> int:
        return self.corrida(minuto, "capture_new_sales", "table-stats", estado, 0.5, filas, error)

    def conteo(self, corrida: int, tabla: str, filas: int, fecha: str | None = None) -> None:
        self.con.execute(
            "INSERT INTO app_pipeline_table_stats VALUES (?, ?, ?, ?, ?)",
            [corrida, tabla.split("_")[0], tabla, filas, fecha],
        )

    def envio(self, corrida: int, minuto: float, estado="success", error=None) -> None:
        fin = INICIO + timedelta(minutes=minuto)
        self.con.execute(
            "INSERT INTO app_pipeline_steps SELECT COUNT(*) + 1, ?, 99, 'envio_nube', ?, ?, ?, 1, NULL,"
            " 'datos (18.1 MB)', ? FROM app_pipeline_steps",
            [corrida, fin, fin, estado, error],
        )

    def ver(self, **kw) -> dict:
        return armar_actividad(
            lambda sql, params=None: self.con.execute(sql, params or []).fetchall(), **kw
        )


@pytest.fixture
def h() -> _Historial:
    return _Historial()


def test_cada_actualizacion_sale_en_una_sola_fila_con_lo_nuevo(h: _Historial) -> None:
    h.completa(0, ventas=100, lineas=300)
    segunda = h.completa(10, ventas=106, lineas=314)
    h.completa(20, ventas=106, lineas=314)

    cargas = h.ver()["cargas"]

    assert [c["facturas_nuevas"] for c in cargas] == [0, 6, None]
    assert cargas[1]["id"] == segunda
    assert cargas[1]["tablas"] == [
        {"tabla": "silver_fact_ventas", "antes": 100, "ahora": 106, "nuevas": 6},
        {"tabla": "silver_fact_ventas_detalle", "antes": 300, "ahora": 314, "nuevas": 14},
    ]
    assert [c["id"] for c in h.ver(filtro="novedades")["cargas"]] == [segunda]


def test_dice_a_que_hora_se_envio_o_por_que_no(h: _Historial) -> None:
    primera = h.completa(0, 100, 300)
    h.envio(primera + 1, 5.5)
    segunda = h.completa(10, 101, 301, estado="failed", error="Upload a R2 falló")
    h.envio(segunda + 1, 16, "failed", "ConnectionError: sin internet")

    datos = h.ver()

    assert datos["cargas"][0]["envio"]["estado"] == "failed"
    assert datos["cargas"][0]["envio"]["error"] == "ConnectionError: sin internet"
    assert datos["cargas"][1]["envio"]["fin"] == INICIO + timedelta(minutes=5.5)
    assert datos["resumen"]["ultimo_envio"] == INICIO + timedelta(minutes=5.5)


def test_si_reintenta_el_envio_vale_el_ultimo(h: _Historial) -> None:
    carga = h.completa(0, 100, 300)
    h.envio(carga + 1, 6, "failed", "sin internet")
    h.envio(carga + 1, 7)

    assert h.ver()["cargas"][0]["envio"]["estado"] == "success"


def test_una_carga_que_se_corto_no_queda_en_ejecucion(h: _Historial) -> None:
    cortada = h.corrida(0, estado="running", dura=None)
    h.completa(30, 100, 300)
    actual = h.corrida(40, "refresh_motoshop", estado="running", dura=None)

    assert {c["id"]: c["estado"] for c in h.ver()["cargas"]}[cortada] == "interrumpida"
    assert h.ver()["cargas"][0]["id"] == actual
    assert h.ver()["cargas"][0]["estado"] == "running"
    assert [c["id"] for c in h.ver(filtro="fallidas")["cargas"]] == [cortada]


def test_junta_las_capturas_seguidas_que_no_trajeron_nada(h: _Historial) -> None:
    for minuto in (0, 2, 4):
        h.captura(minuto, "failed")
    con_venta = h.captura(6, filas=1)
    h.conteo(con_venta, "silver_fact_ventas", 101, "2026-12-21")
    h.captura(8)
    h.captura(10)

    cargas = h.ver()["cargas"]

    assert [(c["estado"], c["veces"]) for c in cargas] == [("success", 2), ("success", 1), ("failed", 3)]
    assert cargas[0]["desde"] == INICIO + timedelta(minutes=8)
    assert cargas[0]["facturas_nuevas"] == 0
    assert h.ver()["resumen"]["por_dia"] == [
        {"dia": "2026-12-21", "cargas": 6, "fallidas": 3, "facturas": 1}
    ]


def test_una_factura_con_ano_imposible_no_es_la_ultima(h: _Historial) -> None:
    h.completa(0, 100, 300)
    h.conteo(2, "bronze_facventas", 100, "9876-01-01 08:11:29")

    assert h.ver()["resumen"]["ultima_factura"] == "2026-12-21"

    h.completa(10, 101, 301)
    h.conteo(4, "bronze_facventas", 101, "2026-12-21 18:56:24")
    assert h.ver()["resumen"]["ultima_factura"] == "2026-12-21 18:56:24"


def test_un_historial_vacio_o_sin_conteos_no_falla(h: _Historial) -> None:
    assert h.ver() == {
        "cargas": [],
        "resumen": {
            "ultima_carga": None,
            "ultima_carga_exitosa": None,
            "ultimo_envio": None,
            "ultima_factura": None,
            "por_dia": [],
        },
    }
    h.con.execute("DROP TABLE app_pipeline_table_stats")
    h.corrida(0)
    assert h.ver()["cargas"][0]["facturas_nuevas"] is None

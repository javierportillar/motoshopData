"""Comprobantes de egreso (S02) → silver: transformación, reemplazo y fallos.

Las filas imitan lo que SgHermes escribe de verdad (MasVital, CE 1-3 de
2026-06): encabezado en ``comprobantes`` con ``codpag``/``codcos`` vacíos y
causación en ``detcuentas`` (débito a la cuenta de gasto, crédito a caja).
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from pipeline import egresos  # noqa: E402


def _encabezado(numero, fecha, total, estado="B", obs="PAGO FLETE"):
    return {
        "numegr": numero,
        "codclas": "S02",
        "preegr": "CE",
        "fecegr": fecha,
        "nitter": "100",
        "cliegr": "FAMILIA MASVITAL",
        "obsegr": obs,
        "subegr": total,
        "totegr": total,
        "codpag": "",
        "codcaj": "",
        "estegr": estado,
    }


def _linea(numero, item, cuenta, nombre, deb, hab):
    return {
        "numnum": numero,
        "codclas": "S02",
        "prenum": "CE",
        "numite": item,
        "codcue": cuenta,
        "nomcue": nombre,
        "detcue": nombre,
        "valdeb": deb,
        "valhab": hab,
        "nitter": "100",
    }


ENCABEZADOS = [
    _encabezado("1", datetime(2026, 6, 12, 12, 19, 37), 83700.0),
    _encabezado("2", datetime(2026, 6, 12, 12, 25, 53), 52400.0, obs="COMPRA UTENCILIOS"),
]
LINEAS = [
    _linea("2", 1, "519525", "Elementos de aseo y cafetería", 52400.0, 0.0),
    _linea("2", 2, "11050501", "Caja general", 0.0, 52400.0),
    _linea("1", 1, "523550", "Transporte, fletes y acarreos", 83700.0, 0.0),
    _linea("1", 2, "11050501", "Caja general", 0.0, 83700.0),
]


class _Cursor:
    def __init__(self, resultados, falla=None):
        self._resultados = resultados
        self._falla = falla
        self._filas: list[tuple] = []
        self.description: list[tuple] = []

    def execute(self, sql, params):
        if self._falla:
            raise self._falla
        assert params == ("S02",)
        filas = self._resultados["comprobantes" if "FROM comprobantes" in sql else "detcuentas"]
        columnas = list(filas[0].keys()) if filas else ["x"]
        self.description = [(c,) for c in columnas]
        self._filas = [tuple(f[c] for c in columnas) for f in filas]

    def fetchall(self):
        return self._filas

    def close(self):
        pass


class _Conexion:
    def __init__(self, encabezados, lineas, falla=None):
        self._resultados = {"comprobantes": encabezados, "detcuentas": lineas}
        self._falla = falla
        self.cerrada = False

    def cursor(self):
        return _Cursor(self._resultados, self._falla)

    def close(self):
        self.cerrada = True


@pytest.fixture
def con():
    conexion = duckdb.connect(":memory:")
    yield conexion
    conexion.close()


def test_transformar_toma_la_fecha_del_encabezado_y_ordena():
    encabezados, lineas = egresos.transformar(ENCABEZADOS, LINEAS)

    assert [e[0] for e in encabezados] == ["1", "2"]
    primero = dict(zip(egresos.COLUMNAS_ENCABEZADOS, encabezados[0]))
    assert primero["business_date"] == date(2026, 6, 12)
    assert primero["total"] == 83700.0
    assert primero["estado_documento"] == "B"
    assert [(linea[0], linea[3]) for linea in lineas] == [("1", 1), ("1", 2), ("2", 1), ("2", 2)]
    assert all(linea[-1] == date(2026, 6, 12) for linea in lineas)


def test_transformar_deja_un_solo_encabezado_por_numero_y_descarta_huerfanas():
    repetido = _encabezado("1", datetime(2026, 6, 13, 9, 0), 90000.0, estado="a")
    sin_fecha = _encabezado("9", "0000-00-00 00:00:00", 1000.0)
    huerfana = _linea("77", 1, "519525", "Aseo", 5000.0, 0.0)

    encabezados, lineas = egresos.transformar(
        [*ENCABEZADOS, repetido, sin_fecha], [*LINEAS, huerfana]
    )

    assert [e[0] for e in encabezados] == ["1", "2"]
    uno = dict(zip(egresos.COLUMNAS_ENCABEZADOS, encabezados[0]))
    assert uno["total"] == 90000.0
    assert uno["estado_documento"] == "A"
    assert {linea[0] for linea in lineas} == {"1", "2"}
    # Las líneas del "1" quedan con la fecha del encabezado vigente.
    assert {linea[-1] for linea in lineas if linea[0] == "1"} == {date(2026, 6, 13)}


def test_refrescar_reemplaza_las_tablas_y_avisa_si_cambiaron(con):
    mysql = _Conexion(ENCABEZADOS, LINEAS)

    assert egresos.refrescar(con, mysql) is True
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos_detalle").fetchone()[0] == 4
    # Una conexión ajena no se cierra.
    assert mysql.cerrada is False

    # Mismo contenido: no hay cambio que subir.
    assert egresos.refrescar(con, _Conexion(ENCABEZADOS, LINEAS)) is False

    anulado = [_encabezado("1", datetime(2026, 6, 12, 12, 19, 37), 83700.0, estado="A"), ENCABEZADOS[1]]
    assert egresos.refrescar(con, _Conexion(anulado, LINEAS)) is True
    estado = con.execute(
        "SELECT estado_documento FROM silver_fact_egresos WHERE num_documento = '1'"
    ).fetchone()[0]
    assert estado == "A"


def test_refrescar_sin_egresos_deja_las_tablas_vacias(con):
    assert egresos.refrescar(con, _Conexion([], [])) is True
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos_detalle").fetchone()[0] == 0


def test_refrescar_con_mysql_caido_conserva_el_silver(con):
    egresos.refrescar(con, _Conexion(ENCABEZADOS, LINEAS))

    caida = _Conexion([], [], falla=RuntimeError("Lost connection to MySQL server"))
    assert egresos.refrescar(con, caida) is False
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos").fetchone()[0] == 2


def test_refrescar_sin_mysql_crea_tablas_vacias_para_los_lectores(con, monkeypatch):
    import pipeline.mysql_source as fuente

    monkeypatch.setattr(fuente, "get_mysql_connection", lambda: None)

    assert egresos.refrescar(con) is False
    assert con.execute("SELECT COUNT(*) FROM silver_fact_egresos").fetchone()[0] == 0
    assert egresos.huella(con) is not None


def test_la_api_lee_el_silver_que_escribe_el_pipeline(con):
    """Contrato pipeline → API: mismas tablas y columnas de un lado y del otro."""
    from motoshop_api.erp.cash.egresos_lectura import LectorEgresosReal, egreso_a_json

    egresos.refrescar(con, _Conexion(ENCABEZADOS, LINEAS))

    def consulta(sql, params):
        cursor = con.execute(sql, params)
        columnas = [d[0] for d in cursor.description]
        return [dict(zip(columnas, fila)) for fila in cursor.fetchall()]

    leidos = LectorEgresosReal("masvital", consulta_respaldo=consulta).leer_respaldo(
        date(2026, 6, 1), date(2026, 6, 30)
    )

    por_numero = {e.numero: egreso_a_json(e) for e in leidos}
    assert set(por_numero) == {"1", "2"}
    assert por_numero["2"]["total"] == "52400.00"
    assert por_numero["2"]["cuenta"] == "519525"
    assert por_numero["2"]["origen_tipo"] == "caja"
    assert por_numero["1"]["hora"] == "12:19"


def test_toca_refrescar_la_primera_vez_y_despues_del_intervalo(tmp_path: Path) -> None:
    marca = tmp_path / "out" / "egresos_ultimo_refresco.txt"
    assert egresos.toca_refrescar(marca, cada_minutos=30)

    egresos.marcar_refresco(marca)

    hecho = marca.stat().st_mtime
    assert not egresos.toca_refrescar(marca, cada_minutos=30, ahora=hecho + 29 * 60)
    assert egresos.toca_refrescar(marca, cada_minutos=30, ahora=hecho + 30 * 60)

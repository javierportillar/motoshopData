"""Comprobantes de egreso de SgHermes (S02 / CE) → silver.

SgHermes guarda cada egreso en dos tablas:

- ``comprobantes``: el encabezado. La tabla no tiene PK y también guarda otros
  documentos (S03 ingreso, caja menor…), así que se filtra por ``codclas='S02'``.
- ``detcuentas``: la causación. La línea débito dice el tipo real del egreso
  (la cuenta de gasto o de pasivo que se paga); la línea crédito, de dónde
  salió la plata (caja 1105, bancos 1110…). ``detcuentas.fecdoc`` puede venir
  en 2000-01-20: la fecha buena es la del encabezado.

El volumen es chico (MasVital lleva unos 10 egresos al mes), así que cada
corrida reemplaza las dos tablas enteras: un egreso anulado o corregido días
después queda al día en el siguiente ciclo. Si MySQL no responde, las tablas
que ya existen no se tocan.

Lo usan ``pipeline.run_all`` (corrida diaria) y ``scripts/capture_new_sales.py``
(cada 30 min como mucho, ver ``toca_refrescar``), y lo lee
``motoshop_api.erp.cash.egresos_lectura``. El artefacto chico que baja Render
los incluye (``TABLAS_OPCIONALES`` en ``motoshop_api.metrics.artefacto``).
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb

logger = logging.getLogger(__name__)

#: ``contadores.codcon`` / ``comprobantes.codclas`` del comprobante de egreso.
CLASE_EGRESO = "S02"

TABLA_ENCABEZADOS = "silver_fact_egresos"
TABLA_LINEAS = "silver_fact_egresos_detalle"

# Sólo columnas que existen en SgHermes 9.1 (MotoShop) y 10 (MasVital): la
# versión 10 agrega cdtipag/veridoc/feccrea, que aquí no se leen.
SQL_ENCABEZADOS = """
    SELECT numegr, codclas, preegr, fecegr, nitter, cliegr, obsegr,
           subegr, totegr, codpag, codcaj, estegr
    FROM comprobantes
    WHERE codclas = %s
"""

SQL_LINEAS = """
    SELECT d.numnum, d.codclas, d.prenum, d.numite, d.codcue, p.nomcue,
           d.detcue, d.valdeb, d.valhab, d.nitter
    FROM detcuentas d
    LEFT JOIN cuentaspuc p ON p.codcue = d.codcue
    WHERE d.codclas = %s
"""

DDL_ENCABEZADOS = f"""
    {{crear}} {TABLA_ENCABEZADOS} (
        num_documento      VARCHAR,
        cod_clase          VARCHAR,
        prefijo            VARCHAR,
        fecha_documento_ts TIMESTAMP,
        business_date      DATE,
        nit_tercero        VARCHAR,
        nombre_tercero     VARCHAR,
        concepto           VARCHAR,
        subtotal           DOUBLE,
        total              DOUBLE,
        cod_formapago      VARCHAR,
        cod_caja           VARCHAR,
        estado_documento   VARCHAR
    )
"""

DDL_LINEAS = f"""
    {{crear}} {TABLA_LINEAS} (
        num_documento  VARCHAR,
        cod_clase      VARCHAR,
        prefijo        VARCHAR,
        num_item       INTEGER,
        cod_cuenta     VARCHAR,
        nombre_cuenta  VARCHAR,
        detalle        VARCHAR,
        debito         DOUBLE,
        credito        DOUBLE,
        nit_tercero    VARCHAR,
        business_date  DATE
    )
"""

COLUMNAS_ENCABEZADOS = (
    "num_documento", "cod_clase", "prefijo", "fecha_documento_ts", "business_date",
    "nit_tercero", "nombre_tercero", "concepto", "subtotal", "total",
    "cod_formapago", "cod_caja", "estado_documento",
)
COLUMNAS_LINEAS = (
    "num_documento", "cod_clase", "prefijo", "num_item", "cod_cuenta",
    "nombre_cuenta", "detalle", "debito", "credito", "nit_tercero", "business_date",
)


def _texto(valor: Any) -> str:
    return "" if valor is None else str(valor).strip()


def _numero(valor: Any) -> float:
    try:
        return float(valor or 0)
    except (TypeError, ValueError):
        return 0.0


def _entero(valor: Any) -> int:
    try:
        return int(float(valor or 0))
    except (TypeError, ValueError):
        return 0


def _fecha_hora(valor: Any) -> datetime | None:
    """DATETIME de MySQL → ``datetime``; ``None`` si viene vacío o en ceros."""
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day)
    texto = _texto(valor)
    if not texto or texto.startswith("0000"):
        return None
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(texto[:19], formato)
        except ValueError:
            continue
    return None


def _filas(cursor: Any, sql: str, params: tuple) -> list[dict[str, Any]]:
    cursor.execute(sql, params)
    columnas = [d[0] for d in cursor.description]
    return [dict(zip(columnas, fila)) for fila in cursor.fetchall()]


def leer_de_mysql(mysql_conn: Any) -> tuple[list[dict], list[dict]]:
    """Encabezados y líneas S02 tal como están en SgHermes (sin transformar)."""
    cursor = mysql_conn.cursor()
    try:
        encabezados = _filas(cursor, SQL_ENCABEZADOS, (CLASE_EGRESO,))
        lineas = _filas(cursor, SQL_LINEAS, (CLASE_EGRESO,))
    finally:
        cursor.close()
    return encabezados, lineas


def transformar(
    encabezados: list[dict], lineas: list[dict]
) -> tuple[list[tuple], list[tuple]]:
    """Filas crudas de MySQL → filas de silver.

    - Un número repetido (la tabla no tiene PK) se queda con el encabezado más
      reciente, para no contar dos veces el mismo egreso.
    - Se descartan los encabezados sin fecha y las líneas sin encabezado.
    - La fecha de la línea es la del encabezado.
    """
    por_numero: dict[str, dict] = {}
    sin_fecha = 0
    for fila in encabezados:
        numero = _texto(fila.get("numegr"))
        fecha = _fecha_hora(fila.get("fecegr"))
        if not numero or fecha is None:
            sin_fecha += 1
            continue
        previo = por_numero.get(numero)
        if previo is None or fecha >= previo["fecha"]:
            por_numero[numero] = {**fila, "fecha": fecha}
    if sin_fecha:
        logger.warning("egresos: %d encabezados sin número o sin fecha, omitidos", sin_fecha)

    filas_encabezados: list[tuple] = []
    for numero, fila in sorted(por_numero.items()):
        fecha: datetime = fila["fecha"]
        filas_encabezados.append((
            numero,
            _texto(fila.get("codclas")) or CLASE_EGRESO,
            _texto(fila.get("preegr")),
            fecha,
            fecha.date(),
            _texto(fila.get("nitter")),
            _texto(fila.get("cliegr")),
            _texto(fila.get("obsegr")),
            _numero(fila.get("subegr")),
            _numero(fila.get("totegr")),
            _texto(fila.get("codpag")),
            _texto(fila.get("codcaj")),
            _texto(fila.get("estegr")).upper(),
        ))

    filas_lineas: list[tuple] = []
    huerfanas = 0
    for fila in lineas:
        numero = _texto(fila.get("numnum"))
        encabezado = por_numero.get(numero)
        if encabezado is None:
            huerfanas += 1
            continue
        filas_lineas.append((
            numero,
            _texto(fila.get("codclas")) or CLASE_EGRESO,
            _texto(fila.get("prenum")) or _texto(encabezado.get("preegr")),
            _entero(fila.get("numite")),
            _texto(fila.get("codcue")),
            _texto(fila.get("nomcue")),
            _texto(fila.get("detcue")),
            _numero(fila.get("valdeb")),
            _numero(fila.get("valhab")),
            _texto(fila.get("nitter")),
            encabezado["fecha"].date(),
        ))
    if huerfanas:
        logger.info("egresos: %d líneas de detcuentas sin encabezado, omitidas", huerfanas)
    filas_lineas.sort(key=lambda f: (f[0], f[3], f[4]))
    return filas_encabezados, filas_lineas


def asegurar_tablas(con: duckdb.DuckDBPyConnection) -> None:
    """Crea las tablas vacías si no existen, para que los lectores no fallen."""
    con.execute(DDL_ENCABEZADOS.format(crear="CREATE TABLE IF NOT EXISTS"))
    con.execute(DDL_LINEAS.format(crear="CREATE TABLE IF NOT EXISTS"))


def huella(con: duckdb.DuckDBPyConnection) -> str | None:
    """Resumen del contenido actual (``None`` si las tablas no existen)."""
    try:
        encabezados = con.execute(
            f"SELECT * FROM {TABLA_ENCABEZADOS} ORDER BY num_documento"
        ).fetchall()
        lineas = con.execute(
            f"SELECT * FROM {TABLA_LINEAS} "
            "ORDER BY num_documento, num_item, cod_cuenta, debito, credito"
        ).fetchall()
    except duckdb.CatalogException:
        return None
    return hashlib.sha256(repr((encabezados, lineas)).encode("utf-8")).hexdigest()


def escribir_silver(
    con: duckdb.DuckDBPyConnection,
    filas_encabezados: list[tuple],
    filas_lineas: list[tuple],
) -> None:
    """Reemplaza las dos tablas en una sola transacción."""
    marcas = ", ".join(["?"] * len(COLUMNAS_ENCABEZADOS))
    marcas_lineas = ", ".join(["?"] * len(COLUMNAS_LINEAS))
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute(DDL_ENCABEZADOS.format(crear="CREATE OR REPLACE TABLE"))
        con.execute(DDL_LINEAS.format(crear="CREATE OR REPLACE TABLE"))
        if filas_encabezados:
            con.executemany(
                f"INSERT INTO {TABLA_ENCABEZADOS} VALUES ({marcas})", filas_encabezados
            )
        if filas_lineas:
            con.executemany(
                f"INSERT INTO {TABLA_LINEAS} VALUES ({marcas_lineas})", filas_lineas
            )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def refrescar(con: duckdb.DuckDBPyConnection, mysql_conn: Any | None = None) -> bool:
    """Lee los egresos de MySQL y reemplaza el silver. ``True`` si cambió algo.

    Nunca lanza: un fallo deja las tablas como estaban (o vacías si no
    existían) y se registra en el log. Si no recibe ``mysql_conn`` abre y
    cierra su propia conexión con ``pipeline.mysql_source``.
    """
    propia = mysql_conn is None
    try:
        if propia:
            from pipeline.mysql_source import get_mysql_connection

            mysql_conn = get_mysql_connection()
        if mysql_conn is None:
            logger.info("egresos: MySQL no disponible, se conserva el silver actual")
            asegurar_tablas(con)
            return False
        antes = huella(con)
        encabezados, lineas = leer_de_mysql(mysql_conn)
        filas_encabezados, filas_lineas = transformar(encabezados, lineas)
        escribir_silver(con, filas_encabezados, filas_lineas)
        cambio = huella(con) != antes
        logger.info(
            "egresos: %d comprobantes y %d líneas en silver%s",
            len(filas_encabezados),
            len(filas_lineas),
            " (cambiaron)" if cambio else "",
        )
        return cambio
    except Exception as exc:  # noqa: BLE001 — nunca tumbar el pipeline por egresos
        logger.warning("egresos: no se pudo refrescar el silver: %s", exc)
        try:
            asegurar_tablas(con)
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        if propia and mysql_conn is not None:
            try:
                mysql_conn.close()
            except Exception:  # noqa: BLE001
                pass


def toca_refrescar(marca: Path, *, cada_minutos: int, ahora: float | None = None) -> bool:
    """``True`` si nunca se refrescó o pasaron ``cada_minutos`` desde la marca.

    La captura de ventas corre cada pocos minutos; releer todos los egresos en
    cada ciclo sería consultar ``detcuentas`` entera sin necesidad.
    """
    try:
        ultima = marca.stat().st_mtime
    except OSError:
        return True
    referencia = time.time() if ahora is None else ahora
    return referencia - ultima >= cada_minutos * 60


def marcar_refresco(marca: Path) -> None:
    """Deja la marca de la última lectura de egresos (nunca lanza)."""
    try:
        marca.parent.mkdir(parents=True, exist_ok=True)
        marca.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    except OSError as exc:
        logger.warning("egresos: no se pudo guardar la marca %s: %s", marca, exc)

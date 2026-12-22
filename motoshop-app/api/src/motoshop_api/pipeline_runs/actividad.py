"""Las cargas de datos contadas para una persona: cuándo, qué llegó y si se envió.

El historial guarda dos filas por carga completa (la tarea y sus conteos) y el
total de filas de cada tabla. Aquí se juntan y se compara cada conteo con el de
la carga anterior, así que también sirve para las cargas ya guardadas.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Literal

Filtro = Literal["todas", "novedades", "fallidas"]

DIAS = 14
#: Lo anotan los PC al terminar de subir (``registrar_envio``).
PASO_ENVIO = "envio_nube"
CAPTURA = "capture_new_sales"
VENTAS = "silver_fact_ventas"
#: La única tabla que trae la hora de la última factura, no sólo el día.
VENTAS_CON_HORA = "bronze_facventas"
#: Una tarea que nunca cerró sólo puede ser dueña de conteos que empezaron pronto.
_MARGEN_SIN_CIERRE = timedelta(minutes=10)
#: Corridas hacia atrás donde buscar el conteo anterior al primer día que se muestra.
_CORRIDAS_PREVIAS = 1000

Consultar = Callable[..., list[tuple]]


def _unir_filas(filas: list[tuple]) -> list[dict]:
    """Una carga por elemento, de la más vieja a la más nueva."""
    cargas: list[dict] = []
    ultima_de: dict[str, dict] = {}
    for id_, nombre, inicio, fin, estado, duracion, procesadas, origen, error in filas:
        es_conteo = nombre == "run_all" and origen == "table-stats"
        if es_conteo:
            tarea = next(
                (c for c in reversed(cargas) if c["tipo"] == "completa" and c["_tarea"]), None
            )
            if tarea is not None and len(tarea["_ids"]) == 1:
                limite = tarea["fin"] or tarea["inicio"] + _MARGEN_SIN_CIERRE
                if tarea["inicio"] <= inicio <= limite:
                    tarea["_ids"].append(id_)
                    tarea["error"] = tarea["error"] or error
                    continue
        carga = {
            "id": id_,
            "tipo": "captura" if nombre == CAPTURA else "completa",
            "inicio": inicio,
            "fin": fin,
            "estado": estado,
            "duracion_segundos": duracion,
            "error": error,
            "_ids": [id_],
            "_tarea": not es_conteo,
            "_procesadas": procesadas,
        }
        # Si ya empezó otra del mismo tipo, la que sigue "en ejecución" se cortó.
        anterior = ultima_de.get(carga["tipo"])
        if anterior is not None and anterior["estado"] == "running":
            anterior["estado"] = "interrumpida"
        ultima_de[carga["tipo"]] = carga
        cargas.append(carga)
    return cargas


def _leer_conteos(consultar: Consultar, desde_id: int) -> dict[int, list[tuple]]:
    hay = consultar(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_name = 'app_pipeline_table_stats'"
    )[0][0]
    conteos: dict[int, list[tuple]] = {}
    if not hay:
        return conteos
    for run_id, *resto in consultar(
        """
        WITH conteos AS (
            SELECT run_id, table_name, row_count, max_date,
                   LAG(row_count) OVER (PARTITION BY table_name ORDER BY run_id) AS antes
            FROM app_pipeline_table_stats
            WHERE row_count >= 0 AND run_id >= ?
              AND (starts_with(table_name, 'silver_') OR table_name = ?)
        )
        SELECT run_id, table_name, antes, row_count, max_date
        FROM conteos WHERE run_id >= ? ORDER BY run_id, table_name
        """,
        [desde_id - _CORRIDAS_PREVIAS, VENTAS_CON_HORA, desde_id],
    ):
        conteos.setdefault(run_id, []).append(tuple(resto))
    return conteos


def _leer_envios(consultar: Consultar, desde_id: int) -> dict[int, dict]:
    """El último intento de envío de cada corrida."""
    return {
        run_id: {"estado": estado, "inicio": inicio, "fin": fin, "detalle": detalle, "error": error}
        for run_id, estado, inicio, fin, detalle, error in consultar(
            "SELECT run_id, status, started_at, finished_at, log_excerpt, error_message "
            "FROM app_pipeline_steps WHERE step_name = ? AND run_id >= ? ORDER BY id",
            [PASO_ENVIO, desde_id],
        )
    }


def _completar(carga: dict, conteos: dict[int, list[tuple]], envios: dict[int, dict]) -> None:
    ids = carga.pop("_ids")
    procesadas = carga.pop("_procesadas")
    carga.pop("_tarea")
    filas = [fila for id_ in ids for fila in conteos.get(id_, [])]
    # SgHermes tiene facturas con años imposibles (9876): no pueden ser la última.
    tope = (carga["inicio"] + timedelta(days=1)).isoformat(sep=" ")
    fechas = {tabla: fecha for tabla, _antes, _ahora, fecha in filas if fecha and fecha <= tope}

    carga["tablas"] = [
        {"tabla": tabla, "antes": antes, "ahora": ahora, "nuevas": ahora - antes}
        for tabla, antes, ahora, _fecha in filas
        if tabla != VENTAS_CON_HORA and antes is not None and ahora != antes
    ]
    antes, ahora = next(((a, b) for tabla, a, b, _fecha in filas if tabla == VENTAS), (None, None))
    if antes is not None:
        carga["facturas_nuevas"] = ahora - antes
    elif carga["tipo"] == "captura" and carga["estado"] == "success":
        # La captura sólo guarda conteos cuando encontró ventas.
        carga["facturas_nuevas"] = procesadas or 0
    else:
        carga["facturas_nuevas"] = None
    carga["ultima_factura"] = fechas.get(VENTAS_CON_HORA) or fechas.get(VENTAS)
    carga["envio"] = next((envios[id_] for id_ in reversed(ids) if id_ in envios), None)


def _fallida(carga: dict) -> bool:
    return carga["estado"] in {"failed", "interrumpida"}


def _con_novedades(carga: dict) -> bool:
    return bool(carga["tablas"] or carga["facturas_nuevas"])


def _agrupar_capturas(cargas: list[dict]) -> list[dict]:
    """Junta las capturas seguidas que no trajeron nada (hay una cada 2 min).

    ``cargas`` va de la más nueva a la más vieja: queda la más nueva, con
    ``desde`` y ``veces``.
    """
    grupos: list[dict] = []
    for carga in cargas:
        previa = grupos[-1] if grupos else None
        if (
            previa is not None
            and carga["tipo"] == previa["tipo"] == "captura"
            and carga["estado"] == previa["estado"]
            and carga["error"] == previa["error"]
            and not carga["envio"]
            and not previa["envio"]
            and not _con_novedades(carga)
            and not _con_novedades(previa)
        ):
            previa["desde"] = carga["inicio"]
            previa["veces"] += 1
        else:
            grupos.append({**carga, "desde": carga["inicio"], "veces": 1})
    return grupos


def _resumir(cargas: list[dict]) -> dict:
    por_dia: dict[str, dict] = {}
    for carga in cargas:
        dia = carga["inicio"].date().isoformat()
        total = por_dia.setdefault(dia, {"dia": dia, "cargas": 0, "fallidas": 0, "facturas": 0})
        total["cargas"] += 1
        total["fallidas"] += _fallida(carga)
        total["facturas"] += carga["facturas_nuevas"] or 0
    ultima = cargas[-1] if cargas else None
    enviadas = [c["envio"] for c in cargas if c["envio"] and c["envio"]["estado"] == "success"]
    facturas = [c["ultima_factura"] for c in cargas if c["ultima_factura"]]
    buenas = [c for c in cargas if c["estado"] == "success"]
    return {
        "ultima_carga": {k: ultima[k] for k in ("inicio", "fin", "estado")} if ultima else None,
        "ultima_carga_exitosa": buenas[-1]["fin"] if buenas else None,
        "ultimo_envio": max((e["fin"] for e in enviadas), default=None),
        "ultima_factura": max(facturas, default=None),
        "por_dia": list(por_dia.values()),
    }


def armar_actividad(consultar: Consultar, *, filtro: Filtro = "todas", limite: int = 30) -> dict:
    filas = consultar(
        "SELECT id, pipeline_name, started_at, finished_at, status, duration_seconds, "
        "rows_processed, triggered_by, error_message FROM app_pipeline_runs "
        "WHERE started_at >= (SELECT MAX(started_at) FROM app_pipeline_runs)::DATE "
        f"- INTERVAL {DIAS - 1} DAY ORDER BY id"
    )
    cargas = _unir_filas(filas)
    if cargas:
        desde_id = filas[0][0]
        conteos = _leer_conteos(consultar, desde_id)
        envios = _leer_envios(consultar, desde_id)
        for carga in cargas:
            _completar(carga, conteos, envios)
    elegir = {"todas": lambda _c: True, "novedades": _con_novedades, "fallidas": _fallida}[filtro]
    return {
        "cargas": _agrupar_capturas([c for c in reversed(cargas) if elegir(c)])[:limite],
        "resumen": _resumir(cargas),
    }


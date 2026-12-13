"""Facturas del día desde el respaldo de la nube, para cuando la PC está apagada.

Cada PC sube a R2, cada pocos minutos, el DuckDB con las facturas de SgHermes
(``silver_fact_ventas`` y ``silver_fact_ventas_detalle``). Render no tiene la
MySQL del negocio, así que sin este respaldo la página de facturas se quedaba
vacía en cuanto se apagaba la PC.

El respaldo no trae el journal del POS web (vive en la MySQL de la PC), así que
no distingue las ventas del POS de las que se facturaron en el escritorio:
devuelve todas las facturas del día, marcadas con ``origen = None``. Tampoco
trae los pagos ni la fecha de anulación; la forma de pago sale del encabezado.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any

Consulta = Callable[[str, list[Any]], list[dict[str, Any]]]

#: Notas de devolución: no son facturas de venta (mismo criterio que el
#: listado del día en ``metrics.repo_duckdb``).
_CLASE_DEVOLUCION = "S16"

_SQL_ENCABEZADOS = """
    SELECT num_documento, cod_clase, prefijo, fecha_documento_ts,
           nit_cliente, nombre_cliente, nit_vendedor, cod_formapago,
           total_factura, estado_documento
    FROM silver_fact_ventas
    WHERE business_date = CAST(? AS DATE)
      AND cod_clase <> ?
    ORDER BY fecha_documento_ts DESC NULLS LAST, num_documento DESC
"""

# El detalle manda: en días recientes el encabezado a veces llega después que
# sus líneas, y esas facturas no deben desaparecer del respaldo.
_SQL_LINEAS = """
    SELECT num_documento, cod_clase, num_item, cod_producto, nombre_detalle,
           cantidad, valor_unitario, total_detalle, cod_bodega
    FROM silver_fact_ventas_detalle
    WHERE business_date = CAST(? AS DATE)
      AND cod_clase <> ?
    ORDER BY num_documento, num_item
"""

_SQL_ULTIMA_FACTURA = "SELECT MAX(fecha_documento_ts) AS ultima FROM silver_fact_ventas"


def _texto(valor: Any) -> str:
    return "" if valor is None else str(valor).strip()


def _importe(valor: Any) -> str:
    """Importe como texto con dos decimales (la API del ERP nunca usa float)."""
    try:
        return f"{float(valor or 0):.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _cantidad(valor: Any) -> str:
    try:
        numero = round(float(valor or 0), 3)
    except (TypeError, ValueError):
        return "0"
    texto = f"{numero:.3f}".rstrip("0").rstrip(".")
    return texto or "0"


def _hora(ts: Any) -> str:
    if hasattr(ts, "strftime"):
        return ts.strftime("%H:%M")
    texto = _texto(ts)
    return texto[11:16] if len(texto) >= 16 else ""


def _iso(ts: Any) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, datetime.datetime):
        return ts.isoformat(timespec="minutes")
    if hasattr(ts, "isoformat"):
        return ts.isoformat()
    return _texto(ts) or None


def ventas_del_respaldo(
    consultar: Consulta,
    fecha: datetime.date,
    limite: int,
    *,
    motivo: str,
) -> dict[str, Any]:
    """Arma la respuesta de ``GET /api/pos/sales`` con el respaldo de la nube.

    Misma forma que la lectura en vivo, más ``fuente = "respaldo"`` y un bloque
    ``respaldo`` que dice hasta qué factura llega la copia y por qué se usó.
    """
    from motoshop_api.metrics.repo_duckdb import _formapago_label

    dia = fecha.isoformat()
    encabezados = consultar(_SQL_ENCABEZADOS, [dia, _CLASE_DEVOLUCION])
    lineas = consultar(_SQL_LINEAS, [dia, _CLASE_DEVOLUCION])
    ultima = consultar(_SQL_ULTIMA_FACTURA, [])

    por_doc_lineas: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for fila in lineas:
        clave = (_texto(fila["num_documento"]), _texto(fila["cod_clase"]))
        por_doc_lineas.setdefault(clave, []).append({
            "numite": int(fila["num_item"] or 0),
            "codprod": _texto(fila["cod_producto"]),
            "nomdet": _texto(fila["nombre_detalle"]),
            "candet": _cantidad(fila["cantidad"]),
            "valuni": _importe(fila["valor_unitario"]),
            "totdet": _importe(fila["total_detalle"]),
            "codbod": _texto(fila["cod_bodega"]),
            "codmed": "",
        })

    ventas: list[dict[str, Any]] = []
    vistos: set[tuple[str, str]] = set()
    for doc in encabezados:
        clave = (_texto(doc["num_documento"]), _texto(doc["cod_clase"]))
        if clave in vistos:
            continue
        vistos.add(clave)
        ts = doc["fecha_documento_ts"]
        numero, clase = clave
        prefijo = _texto(doc["prefijo"])
        estado = _texto(doc["estado_documento"]).upper()
        codpag = _texto(doc["cod_formapago"])
        ventas.append({
            "numfven": numero,
            "codclase": clase,
            "prefijo": prefijo,
            "documento": f"{prefijo}{numero}",
            "fecha": dia,
            "hora": _hora(ts),
            "cliente": _texto(doc["nombre_cliente"]),
            "nitter": _texto(doc["nit_cliente"]),
            "vendedor": _texto(doc["nit_vendedor"]),
            "caja": "",
            "formapago": _formapago_label(codpag) if codpag else "",
            "total": _importe(doc["total_factura"]),
            "estado": estado,
            "cajero": "",
            "anulada": estado == "A",
            "fecha_anulacion": None,
            "origen": None,
            "lineas": por_doc_lineas.get(clave, []),
            "pagos": [],
        })

    # Facturas con líneas pero sin encabezado todavía (lag del pipeline): se
    # listan igual, con el total sumado de sus líneas.
    for clave, filas in por_doc_lineas.items():
        if clave in vistos:
            continue
        numero, clase = clave
        ventas.append({
            "numfven": numero,
            "codclase": clase,
            "prefijo": "",
            "documento": numero,
            "fecha": dia,
            "hora": "",
            "cliente": "",
            "nitter": "",
            "vendedor": "",
            "caja": "",
            "formapago": "",
            "total": _importe(sum(float(f["totdet"]) for f in filas)),
            "estado": "",
            "cajero": "",
            "anulada": False,
            "fecha_anulacion": None,
            "origen": None,
            "lineas": filas,
            "pagos": [],
        })

    return {
        "fecha": dia,
        "ventas": ventas[:limite],
        "fuente": "respaldo",
        "respaldo": {
            "motivo": motivo,
            "ultima_factura": _iso(ultima[0]["ultima"]) if ultima else None,
            "total_facturas": len(ventas),
        },
    }


def consulta_del_respaldo(tenant_id: str) -> Consulta:
    """Lector del DuckDB del negocio (el mismo que usan métricas y Render)."""
    from motoshop_api.metrics.repo_duckdb import get_duckdb_repo

    repo = get_duckdb_repo(tenant_id)
    return lambda sql, params: repo._query(sql, params or None)

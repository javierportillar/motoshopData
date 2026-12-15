"""Lectura en vivo de facturas recién ingresadas en Hermes / POS (MySQL local).

Complementa a DuckDB para la ventana abierta reciente (hoy y últimos días)
cuando la API corre en el nodo local del tenant (`BANK_TENANT` coincide o no
está restringido) y MySQL está accesible.

- Aislamiento multi-tenant: si ``BANK_TENANT`` está definido y no coincide con
  el tenant activo, nunca toca el MySQL local de este proceso.
- Compatibilidad MySQL 5.0 / SQLite (tests): sin CTEs ``WITH`` ni funciones
  modernas; filtros de fecha con rango semiabierto ``[inicio, fin)``.
- Degradación limpia: ante ausencia de MySQL (Render, tests sin factory) cae
  al comportamiento histórico sobre DuckDB.
"""

from __future__ import annotations

import os
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text

from motoshop_api.auth.users import cashier_label
from motoshop_api.config import settings

logger = logging.getLogger(__name__)

BOGOTA_TZ = ZoneInfo("America/Bogota")
VENTANA_DIAS_VIVO = 2


def hoy_bogota() -> date:
    """Fecha de negocio actual en Colombia."""
    return datetime.now(BOGOTA_TZ).date()


def mysql_vivo_disponible(
    tenant: str,
    *,
    mysql_engine_factory: Callable[[], Any] | None = None,
) -> bool:
    """True si este proceso puede leer el MySQL local del tenant pedido."""
    if mysql_engine_factory is not None:
        return True
    if settings.env == "test" or os.environ.get("RENDER"):
        return False
    nodo_tenant = os.environ.get("BANK_TENANT", "").strip().lower()
    if nodo_tenant and nodo_tenant != (tenant or "").strip().lower():
        return False
    return True


def es_fecha_abierta_mysql(date_str: str, *, hoy: date | None = None) -> bool:
    """True para hoy y los últimos ``VENTANA_DIAS_VIVO`` días."""
    try:
        objetivo = date.fromisoformat(str(date_str))
    except ValueError:
        return False
    ref = hoy or hoy_bogota()
    return objetivo >= (ref - timedelta(days=VENTANA_DIAS_VIVO))


def fecha_inicio_ventana_mysql(*, hoy: date | None = None) -> date:
    """Primer día cubierto por la lectura en vivo."""
    ref = hoy or hoy_bogota()
    return ref - timedelta(days=VENTANA_DIAS_VIVO)


def _rango_dia(date_str: str) -> tuple[str, str]:
    inicio = date.fromisoformat(date_str)
    fin = inicio + timedelta(days=1)
    return (f"{inicio.isoformat()} 00:00:00", f"{fin.isoformat()} 00:00:00")


def _hora_de_ts(ts: Any) -> str:
    if hasattr(ts, "strftime"):
        return ts.strftime("%H:%M")
    raw = str(ts or "")
    return raw[11:16] if len(raw) >= 16 else ""


def _texto(valor: Any, default: str = "") -> str:
    limpio = str(valor or "").strip()
    return limpio if limpio else default


def _formatear_fecha_clave(raw: Any) -> str:
    if hasattr(raw, "strftime"):
        return raw.strftime("%Y-%m-%d")
    return str(raw or "")[:10]


def fetch_mysql_daily_totals(
    conn: Any,
    desde: date,
    hasta: date,
) -> dict[str, tuple[float, int]]:
    """Totales diarios ``{YYYY-MM-DD: (total_ventas, num_facturas)}`` desde ``facventas``."""
    hasta_excl = hasta + timedelta(days=1)
    sql = text(
        """
        SELECT
            DATE(fecfven) AS fecha,
            ROUND(COALESCE(SUM(totfven), 0), 2) AS ventas,
            COUNT(*) AS facturas
        FROM facventas
        WHERE fecfven >= :desde
          AND fecfven < :hasta_excl
          AND estfven = 'B'
          AND codclas <> 'S16'
        GROUP BY DATE(fecfven)
        ORDER BY fecha ASC
        """
    )
    rows = conn.execute(
        sql,
        {
            "desde": f"{desde.isoformat()} 00:00:00",
            "hasta_excl": f"{hasta_excl.isoformat()} 00:00:00",
        },
    ).mappings().all()

    out: dict[str, tuple[float, int]] = {}
    for row in rows:
        fecha_s = _formatear_fecha_clave(row.get("fecha"))
        if len(fecha_s) == 10:
            out[fecha_s] = (
                round(float(row.get("ventas") or 0), 2),
                int(row.get("facturas") or 0),
            )

    # Hermes stores POS credit notes in notascxccxp and their product lines in
    # detnotcxccxp. Reduce the affected invoice's business day, even if the
    # return note was issued later.
    try:
        returns_sql = text(
            """
            SELECT DATE(venta.fecfven) AS fecha,
                   ROUND(SUM(ABS(nota.totnot)), 2) AS devoluciones
            FROM notascxccxp nota
            INNER JOIN facventas venta
              ON venta.numfven = nota.numfac
             AND venta.codclas = nota.afeclas
             AND (TRIM(COALESCE(nota.docafe, '')) = '' OR venta.prefven = TRIM(nota.docafe))
             AND venta.estfven = 'B'
            WHERE nota.codclas = 'S16'
              AND COALESCE(nota.estnot, 'B') <> 'A'
              AND TRIM(COALESCE(nota.numfac, '')) <> ''
              AND nota.afeclas = 'S15'
              AND venta.fecfven >= :desde
              AND venta.fecfven < :hasta_excl
            GROUP BY DATE(venta.fecfven)
            """
        )
        return_rows = conn.execute(
            returns_sql,
            {
                "desde": f"{desde.isoformat()} 00:00:00",
                "hasta_excl": f"{hasta_excl.isoformat()} 00:00:00",
            },
        ).mappings().all()
        for row in return_rows:
            fecha_s = _formatear_fecha_clave(row.get("fecha"))
            if fecha_s in out:
                ventas, facturas = out[fecha_s]
                out[fecha_s] = (round(ventas - float(row.get("devoluciones") or 0), 2), facturas)
    except Exception as exc:
        logger.warning("No se pudieron leer las devoluciones POS de notascxccxp: %s", type(exc).__name__)
    return out


def fetch_mysql_day_bundle(
    conn: Any, date_str: str, *, tenant: str | None = None
) -> dict[str, Any]:
    """Lee cabeceras, líneas, pagos y cajeros POS del día desde MySQL."""
    inicio, fin = _rango_dia(date_str)
    sql_headers = text(
        """
        SELECT
            numfven, codclas, prefven, fecfven,
            nitter, clifven, nitvend, venfven,
            codpag, subfven, totdct, totiva, totfven
        FROM facventas
        WHERE fecfven >= :inicio
          AND fecfven < :fin
          AND estfven = 'B'
          AND codclas <> 'S16'
        ORDER BY fecfven ASC, numfven ASC
        """
    )
    raw_headers = [
        dict(r._mapping)
        for r in conn.execute(sql_headers, {"inicio": inicio, "fin": fin})
    ]

    if not raw_headers:
        return {"headers": [], "details": [], "payments": []}

    pares = {
        (_texto(h.get("numfven")), _texto(h.get("codclas")))
        for h in raw_headers
    }
    numeros = sorted({k[0] for k in pares if k[0]})
    clases = sorted({k[1] for k in pares if k[1]})

    details: list[dict[str, Any]] = []
    payments: list[dict[str, Any]] = []
    returns: list[dict[str, Any]] = []
    if numeros and clases:
        sql_details = text(
            """
            SELECT
                numfven, codclas, codprod, nomdet,
                candet, valuni, dctpes, ivapes, totdet, cosprod, numite, codbod
            FROM detfventas
            WHERE codclas IN :clases
              AND numfven IN :numeros
            ORDER BY numfven ASC, numite ASC
            """
        ).bindparams(
            bindparam("clases", expanding=True),
            bindparam("numeros", expanding=True),
        )
        for r in conn.execute(sql_details, {"clases": clases, "numeros": numeros}):
            row = dict(r._mapping)
            if (_texto(row.get("numfven")), _texto(row.get("codclas"))) in pares:
                details.append(row)

        sql_payments = text(
            """
            SELECT
                d.numnum, d.codclas, d.numite, d.codpag,
                COALESCE(NULLIF(TRIM(fp.forpag), ''), d.codpag) AS nombre_formapago,
                d.valpag, d.numpag
            FROM detapago d
            LEFT JOIN formapago fp ON d.codpag = fp.codpag
            WHERE d.codclas IN :clases
              AND d.numnum IN :numeros
              AND COALESCE(d.estado, 'B') != 'A'
            ORDER BY d.numnum ASC, d.numite ASC
            """
        ).bindparams(
            bindparam("clases", expanding=True),
            bindparam("numeros", expanding=True),
        )
        for r in conn.execute(sql_payments, {"clases": clases, "numeros": numeros}):
            row = dict(r._mapping)
            if (_texto(row.get("numnum")), _texto(row.get("codclas"))) in pares:
                payments.append(row)

        sql_returns = text(
            """
            SELECT DISTINCT
                nota.numfac AS factura_numero,
                nota.afeclas AS factura_clase,
                nota.docafe AS factura_prefijo,
                nota.prenot AS nota_prefijo,
                nota.numnot AS numfven,
                nota.codclas,
                nota.prenot AS prefven,
                nota.fecnot AS fecfven,
                nota.totnot AS total_nota,
                d.numite,
                d.codprod,
                d.nomdet,
                d.candet,
                d.valuni,
                d.dctpes,
                d.ivapes,
                d.totdet,
                d.cosprod,
                d.codbod
            FROM notascxccxp nota
            INNER JOIN detnotcxccxp d
              ON d.numnot = nota.numnot
             AND d.codclas = nota.codclas
            WHERE nota.codclas = 'S16'
              AND COALESCE(nota.estnot, 'B') <> 'A'
              AND TRIM(COALESCE(nota.numfac, '')) <> ''
              AND nota.afeclas = 'S15'
              AND nota.numfac IN :numeros
              AND nota.afeclas IN :clases
            """
        ).bindparams(
            bindparam("clases", expanding=True),
            bindparam("numeros", expanding=True),
        )
        try:
            for r in conn.execute(sql_returns, {"clases": clases, "numeros": numeros}):
                row = dict(r._mapping)
                affected_key = (_texto(row.get("factura_numero")), _texto(row.get("factura_clase")))
                if affected_key not in pares:
                    continue
                parent_prefix = next(
                    (_texto(h.get("prefven")) for h in raw_headers
                     if (_texto(h.get("numfven")), _texto(h.get("codclas"))) == affected_key),
                    "",
                )
                ref_prefix = _texto(row.get("factura_prefijo"))
                if ref_prefix and parent_prefix and ref_prefix != parent_prefix:
                    continue
                returns.append(row)
        except Exception as exc:
            # Older reader grants may not include credit-note tables. Keep live sales
            # readable, but surface the missing return source in the logs.
            logger.warning("No se pudieron leer las devoluciones POS del día: %s", type(exc).__name__)

    cajeros = _fetch_pos_cashiers(conn, numeros, clases, tenant) if numeros and clases else {}
    return {
        "headers": raw_headers,
        "details": details,
        "payments": payments,
        "returns": returns,
        "cajeros": cajeros,
    }


def _fetch_pos_cashiers(
    conn: Any, numeros: list[str], clases: list[str], tenant: str | None
) -> dict[tuple[str, str], str]:
    """Login of the cashier of each POS web invoice, from ``app_doc_journal``.

    Until 2026-12-12 the POS left ``facventas.venfven`` empty, so those sales
    showed "(sin asignar)"; the journal still knows who charged them. Degrades
    to no names when the table or the grant is missing.
    """
    docnums = sorted({int(n) for n in numeros if n.isdigit()})
    if not docnums:
        return {}
    filtro_tenant = "AND tenant = :tenant" if tenant else ""
    sql = text(
        f"""
        SELECT codclas, docnum, actor
        FROM app_doc_journal
        WHERE status = 'COMMITTED'
          AND COALESCE(doc_type, '') <> 'anulacion_documento'
          AND codclas IN :clases
          AND docnum IN :docnums
          {filtro_tenant}
        ORDER BY id ASC
        """
    ).bindparams(
        bindparam("clases", expanding=True),
        bindparam("docnums", expanding=True),
    )
    params: dict[str, Any] = {"clases": clases, "docnums": docnums}
    if tenant:
        params["tenant"] = tenant
    cajeros: dict[tuple[str, str], str] = {}
    try:
        for r in conn.execute(sql, params):
            row = dict(r._mapping)
            key = (_texto(row.get("docnum")), _texto(row.get("codclas")))
            actor = _texto(row.get("actor"))
            if actor and key not in cajeros:
                cajeros[key] = actor
    except Exception as exc:
        logger.warning("No se pudo leer el cajero de las ventas POS: %s", type(exc).__name__)
        return {}
    return cajeros


def _vendedor_de(h: dict[str, Any], cajeros: dict[tuple[str, str], str]) -> str:
    """The invoice's seller name: ``venfven``, else the POS cashier, else none."""
    nombre = _texto(h.get("venfven"))
    if nombre:
        return nombre
    actor = cajeros.get((_texto(h.get("numfven")), _texto(h.get("codclas"))))
    if actor:
        return cashier_label(actor)
    return "(sin asignar)"


def _payments_map_from_bundle(
    payments: list[dict[str, Any]],
    formapago_label_fn: Callable[[str], str],
    is_transfer_fn: Callable[[str, str], bool],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for p in payments:
        k = (_texto(p.get("numnum")), _texto(p.get("codclas")))
        cod = _texto(p.get("codpag"), "SIN_COD")
        raw_lbl = _texto(p.get("nombre_formapago"))
        mapped = formapago_label_fn(cod)
        lbl = mapped if mapped != cod else (raw_lbl or mapped)
        out.setdefault(k, []).append(
            {
                "cod_formapago": cod,
                "nombre_formapago": lbl,
                "valor": round(float(p.get("valpag") or 0), 2),
                "referencia": _texto(p.get("numpag")) or None,
                "es_transferencia": is_transfer_fn(cod, lbl),
            }
        )
    return out


def _items_by_invoice(
    details: list[dict[str, Any]],
    costo_ref_map: dict[str, float],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in details:
        key = (_texto(d.get("numfven")), _texto(d.get("codclas")))
        sku = _texto(d.get("codprod"))
        cant = float(d.get("candet") or 0)
        cos_line = float(d.get("cosprod") or 0)
        costo_unit = cos_line if cos_line > 0 else float(costo_ref_map.get(sku, 0.0) or 0.0)
        costo_total = round(costo_unit * cant, 2)
        venta_total = round(float(d.get("totdet") or 0), 2)
        grouped.setdefault(key, []).append(
            {
                "num_item": int(d.get("numite") or 0),
                "cod_producto": sku,
                "nombre": _texto(d.get("nomdet"), sku),
                "cantidad": cant,
                "valor_unitario": round(float(d.get("valuni") or 0), 2),
                "descuento_valor": round(float(d.get("dctpes") or 0), 2),
                "iva_valor": round(float(d.get("ivapes") or 0), 2),
                "total_detalle": venta_total,
                "costo_unitario": round(costo_unit, 2),
                "costo_total": costo_total,
                "ganancia": round(venta_total - costo_total, 2) if costo_total > 0 else None,
                "margen_pct": (
                    round((venta_total - costo_total) / venta_total * 100, 1)
                    if costo_total > 0 and venta_total > 0
                    else None
                ),
                "cod_bodega": _texto(d.get("codbod")) or None,
            }
        )
    return grouped


def _note_totals_by_invoice(
    returns: list[dict[str, Any]],
) -> dict[tuple[str, str], dict[tuple[str, str, str], float]]:
    """Credit-note (S16) totals per invoice, each note counted once."""
    totals: dict[tuple[str, str], dict[tuple[str, str, str], float]] = {}
    for row in returns:
        invoice_key = (
            _texto(row.get("factura_numero")),
            _texto(row.get("factura_clase")),
        )
        note_key = (
            _texto(row.get("numfven")),
            _texto(row.get("codclas")),
            _texto(row.get("nota_prefijo") or row.get("prefven")),
        )
        totals.setdefault(invoice_key, {})[note_key] = abs(float(row.get("total_nota") or 0))
    return totals


def _invoice_net_total(
    h: dict[str, Any],
    items_map: dict[tuple[str, str], list[dict[str, Any]]],
    note_totals: dict[tuple[str, str], dict[tuple[str, str, str], float]],
) -> float:
    """Invoice total (lines when the header has none) minus its credit notes."""
    key = (_texto(h.get("numfven")), _texto(h.get("codclas")))
    tv = round(float(h.get("totfven") or 0), 2)
    if tv <= 0:
        tv = round(sum(it["total_detalle"] for it in items_map.get(key, [])), 2)
    return round(tv - sum(note_totals.get(key, {}).values()), 2)


def _add_to_seller(
    agg: dict[str, dict[str, Any]],
    h: dict[str, Any],
    cajeros: dict[tuple[str, str], str],
    tv: float,
) -> None:
    """Add one invoice to its seller's row.

    One row per name: the same cashier appears with the company NIT on the
    POS sales saved before 2026-12-12 and with her own afterwards, and every
    "(sin asignar)" belongs together. The row keeps the NIT of an invoice
    that really carries the seller (venfven filled).
    """
    vend_nombre = _vendedor_de(h, cajeros)
    vend_nit = _texto(h.get("nitvend")) or None
    entry = agg.setdefault(
        vend_nombre,
        {
            "nombre_vendedor": vend_nombre,
            "nit_vendedor": vend_nit,
            "total_ventas": 0.0,
            "num_facturas": 0,
        },
    )
    if vend_nit and (entry["nit_vendedor"] is None or _texto(h.get("venfven"))):
        entry["nit_vendedor"] = vend_nit
    entry["total_ventas"] += tv
    entry["num_facturas"] += 1


def live_seller_totals(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Net sales per seller for one live day, as "Vendedores del día" shows them."""
    items_map = _items_by_invoice(bundle.get("details", []), {})
    note_totals = _note_totals_by_invoice(bundle.get("returns", []))
    cajeros = bundle.get("cajeros") or {}
    agg: dict[str, dict[str, Any]] = {}
    for h in bundle.get("headers", []):
        _add_to_seller(agg, h, cajeros, _invoice_net_total(h, items_map, note_totals))
    return [{**row, "total_ventas": round(row["total_ventas"], 2)} for row in agg.values()]


def build_live_day_invoices(
    date_str: str,
    bundle: dict[str, Any],
    costo_ref_map: dict[str, float],
    formapago_label_fn: Callable[[str], str],
    is_transfer_fn: Callable[[str, str], bool],
) -> dict[str, Any]:
    """Construye la respuesta de ``/metrics/sales-day-invoices`` desde el bundle MySQL."""
    items_map = _items_by_invoice(bundle.get("details", []), costo_ref_map)
    returns_by_invoice: dict[tuple[str, str], list[dict[str, Any]]] = {}
    totals_by_invoice: dict[tuple[str, str], dict[tuple[str, str, str], float]] = {}
    for row in bundle.get("returns", []):
        invoice_key = (
            _texto(row.get("factura_numero")),
            _texto(row.get("factura_clase")),
        )
        returns_by_invoice.setdefault(invoice_key, []).append(row)
        note_key = (
            _texto(row.get("numfven")),
            _texto(row.get("codclas")),
            _texto(row.get("nota_prefijo") or row.get("prefven")),
        )
        totals_by_invoice.setdefault(invoice_key, {})[note_key] = abs(
            float(row.get("total_nota") or 0)
        )
    pagos_map = _payments_map_from_bundle(
        bundle.get("payments", []),
        formapago_label_fn,
        is_transfer_fn,
    )

    invoices: list[dict[str, Any]] = []
    for h in bundle.get("headers", []):
        num_doc = _texto(h.get("numfven"))
        cod_cls = _texto(h.get("codclas"))
        key = (num_doc, cod_cls)
        items = items_map.get(key, [])
        suma_detalle = round(sum(it["total_detalle"] for it in items), 2)
        total_header = round(float(h.get("totfven") or 0), 2)
        total_original = total_header if total_header > 0 else suma_detalle

        total_devoluciones = round(sum(totals_by_invoice.get(key, {}).values()), 2)
        for returned in returns_by_invoice.get(key, []):
            sku = _texto(returned.get("codprod"))
            cantidad = abs(float(returned.get("candet") or 0))
            costo = float(returned.get("cosprod") or costo_ref_map.get(sku, 0.0) or 0.0)
            total_linea = abs(float(returned.get("totdet") or 0))
            note_prefix = _texto(returned.get("nota_prefijo") or returned.get("prefven"))
            note_number = _texto(returned.get("numfven"))
            items.append({
                "num_item": int(returned.get("numite") or 0),
                "cod_producto": sku,
                "nombre": _texto(returned.get("nomdet"), sku),
                "cantidad": cantidad,
                "valor_unitario": round(float(returned.get("valuni") or 0), 2),
                "descuento_valor": round(float(returned.get("dctpes") or 0), 2),
                "iva_valor": round(float(returned.get("ivapes") or 0), 2),
                "total_detalle": -total_linea,
                "costo_unitario": round(costo, 2),
                "costo_total": -round(costo * cantidad, 2),
                "ganancia": None,
                "margen_pct": None,
                "cod_bodega": _texto(returned.get("codbod")) or None,
                "tipo_movimiento": "devolucion",
                "documento_devolucion": f"{note_prefix}-{note_number}" if note_prefix else note_number,
            })
        total = round(total_original - total_devoluciones, 2)
        inv_costo = sum(it["costo_total"] for it in items)

        cod_fp = _texto(h.get("codpag"), "SIN_COD")
        det_pagos = pagos_map.get(key, [])
        if not det_pagos:
            lbl = formapago_label_fn(cod_fp)
            det_pagos = [
                {
                    "cod_formapago": cod_fp,
                    "nombre_formapago": lbl,
                    "valor": total_original,
                    "referencia": None,
                    "es_transferencia": is_transfer_fn(cod_fp, lbl),
                }
            ]
        elif cod_fp == "SIN_COD":
            cod_fp = det_pagos[0]["cod_formapago"]

        tf_pagos = [p for p in det_pagos if p["es_transferencia"]]
        invoices.append(
            {
                "num_documento": num_doc,
                "cod_clase": cod_cls,
                "prefijo": _texto(h.get("prefven")) or None,
                "hora": _hora_de_ts(h.get("fecfven")),
                "cliente": _texto(h.get("clifven"), "Consumidor final"),
                "vendedor": _vendedor_de(h, bundle.get("cajeros") or {}),
                "cod_formapago": cod_fp,
                "nombre_formapago": formapago_label_fn(cod_fp),
                "subtotal": round(float(h.get("subfven") or 0), 2),
                "total_descuentos": round(float(h.get("totdct") or 0), 2),
                "total_iva": round(float(h.get("totiva") or 0), 2),
                "total": total,
                "total_devoluciones": total_devoluciones,
                "costo_total": round(inv_costo, 2),
                "ganancia": round(total - inv_costo, 2) if inv_costo > 0 else None,
                "margen_pct": (
                    round((total - inv_costo) / total * 100, 1)
                    if inv_costo > 0 and total > 0
                    else None
                ),
                "items": items,
                "pagos": det_pagos,
                "valor_transferencia": (
                    round(sum(float(p["valor"] or 0) for p in tf_pagos), 2)
                    if tf_pagos
                    else None
                ),
            }
        )

    total_dia = sum(inv["total"] for inv in invoices)
    total_items = sum(len(inv["items"]) for inv in invoices)
    total_costo = sum(inv["costo_total"] for inv in invoices)
    return {
        "date": date_str,
        "total_facturas": len(invoices),
        "total_dia": round(total_dia, 2),
        "total_costo": round(total_costo, 2),
        "total_ganancia": round(total_dia - total_costo, 2) if total_costo > 0 else None,
        "total_items": total_items,
        "invoices": invoices,
    }


def build_live_day_detail(
    date_str: str,
    bundle: dict[str, Any],
    costo_ref_map: dict[str, float],
    presentacion_map: dict[str, str | None],
    comparativas: list[dict[str, Any]],
    formapago_label_fn: Callable[[str], str],
    unit_fn: Callable[[str | None], str],
) -> dict[str, Any]:
    """Construye la respuesta de ``/metrics/sales-day-detail`` desde el bundle MySQL."""
    headers = bundle.get("headers", [])
    details = bundle.get("details", [])
    payments = bundle.get("payments", [])
    returns = bundle.get("returns", [])

    items_map = _items_by_invoice(details, costo_ref_map)
    note_totals = _note_totals_by_invoice(returns)
    totals_por_factura: list[float] = []
    por_hora: dict[int, list[float]] = {}
    vendedores_agg: dict[str, dict[str, Any]] = {}

    for h in headers:
        tv = _invoice_net_total(h, items_map, note_totals)
        totals_por_factura.append(tv)

        ts = h.get("fecfven")
        hora_int: int | None = None
        if hasattr(ts, "hour"):
            hora_int = int(ts.hour)
        elif ts and len(str(ts)) >= 13 and str(ts)[11:13].isdigit():
            hora_int = int(str(ts)[11:13])
        if hora_int is not None:
            por_hora.setdefault(hora_int, []).append(tv)

        _add_to_seller(vendedores_agg, h, bundle.get("cajeros") or {}, tv)

    total_ventas = round(sum(totals_por_factura), 2)
    total_facturas = len(headers)
    ticket_promedio = round(total_ventas / total_facturas, 2) if total_facturas > 0 else 0.0
    ticket_mas_alto = round(max(totals_por_factura), 2) if totals_por_factura else 0.0
    items_por_factura = (
        round((len(details) + len(returns)) / total_facturas, 2) if total_facturas > 0 else 0.0
    )

    revenue_detalle = 0.0
    costo_total = 0.0
    productos_agg: dict[tuple[str, str], dict[str, Any]] = {}
    for items in items_map.values():
        for it in items:
            revenue_detalle += it["total_detalle"]
            costo_total += it["costo_total"]
            pk = (it["cod_producto"], it["nombre"])
            if pk not in productos_agg:
                productos_agg[pk] = {
                    "sku": it["cod_producto"],
                    "nombre": it["nombre"],
                    "cantidad": 0.0,
                    "valor": 0.0,
                    "unidad_medida": unit_fn(presentacion_map.get(it["cod_producto"])),
                }
            productos_agg[pk]["cantidad"] += it["cantidad"]
            productos_agg[pk]["valor"] += it["total_detalle"]

    for returned in returns:
        sku = _texto(returned.get("codprod"))
        nombre = _texto(returned.get("nomdet"), sku)
        cantidad = abs(float(returned.get("candet") or 0))
        venta = abs(float(returned.get("totdet") or 0))
        costo = float(returned.get("cosprod") or costo_ref_map.get(sku, 0.0) or 0.0)
        revenue_detalle -= venta
        costo_total -= costo * cantidad
        pk = (sku, nombre)
        if pk not in productos_agg:
            productos_agg[pk] = {
                "sku": sku,
                "nombre": nombre,
                "cantidad": 0.0,
                "valor": 0.0,
                "unidad_medida": unit_fn(presentacion_map.get(sku)),
            }
        productos_agg[pk]["cantidad"] -= cantidad
        productos_agg[pk]["valor"] -= venta

    revenue_detalle = round(revenue_detalle, 2)
    costo_total = round(costo_total, 2)
    margen_bruto = round(revenue_detalle - costo_total, 2)
    margen_pct = round((margen_bruto / revenue_detalle) * 100, 2) if revenue_detalle > 0 else None

    distribucion_horaria = []
    hora_pico = None
    max_hora = 0.0
    for hr in sorted(por_hora):
        vals = por_hora[hr]
        tv_h = round(sum(vals), 2)
        nf_h = len(vals)
        distribucion_horaria.append(
            {
                "hour": hr,
                "total_ventas": tv_h,
                "num_facturas": nf_h,
                "ticket_promedio": round(tv_h / nf_h, 2) if nf_h > 0 else 0.0,
            }
        )
        if tv_h > max_hora:
            max_hora = tv_h
            hora_pico = hr

    productos_top = sorted(
        (
            {
                **p,
                "cantidad": round(p["cantidad"], 2),
                "valor": round(p["valor"], 2),
            }
            for p in productos_agg.values()
        ),
        key=lambda x: x["valor"],
        reverse=True,
    )

    vendedores_top = sorted(
        (
            {
                **v,
                "total_ventas": round(v["total_ventas"], 2),
                "porcentaje": (
                    round((v["total_ventas"] / total_ventas) * 100, 2)
                    if total_ventas > 0
                    else None
                ),
            }
            for v in vendedores_agg.values()
        ),
        key=lambda x: x["total_ventas"],
        reverse=True,
    )[:10]

    # Formas de pago (detapago cuando existe; cabecera facventas si no)
    fp_agg: dict[str, dict[str, Any]] = {}
    if payments:
        for p in payments:
            cod = _texto(p.get("codpag"), "SIN_COD")
            doc_key = (_texto(p.get("numnum")), _texto(p.get("codclas")))
            raw_lbl = _texto(p.get("nombre_formapago"))
            mapped = formapago_label_fn(cod)
            nombre = mapped if mapped != cod else (raw_lbl or mapped)
            entry = fp_agg.setdefault(
                cod, {"cod_formapago": cod, "nombre": nombre, "total_ventas": 0.0, "docs": set()}
            )
            entry["total_ventas"] += float(p.get("valpag") or 0)
            entry["docs"].add(doc_key)
    else:
        for idx, h in enumerate(headers):
            cod = _texto(h.get("codpag"), "SIN_COD")
            doc_key = (_texto(h.get("numfven")), _texto(h.get("codclas")), idx)
            entry = fp_agg.setdefault(
                cod,
                {
                    "cod_formapago": cod,
                    "nombre": formapago_label_fn(cod),
                    "total_ventas": 0.0,
                    "docs": set(),
                },
            )
            entry["total_ventas"] += totals_por_factura[idx]
            entry["docs"].add(doc_key)

    formas_pago = sorted(
        (
            {
                "cod_formapago": f["cod_formapago"],
                "nombre": f["nombre"],
                "total_ventas": round(f["total_ventas"], 2),
                "num_facturas": len(f["docs"]),
                "porcentaje": (
                    round((f["total_ventas"] / total_ventas) * 100, 2)
                    if total_ventas > 0
                    else 0.0
                ),
            }
            for f in fp_agg.values()
        ),
        key=lambda x: x["total_ventas"],
        reverse=True,
    )

    return {
        "date": date_str,
        "total_ventas": total_ventas,
        "total_facturas": total_facturas,
        "ticket_promedio": ticket_promedio,
        "margen_bruto": margen_bruto,
        "margen_porcentaje": margen_pct,
        "items_por_factura": items_por_factura,
        "ticket_mas_alto": ticket_mas_alto,
        "distribucion_horaria": distribucion_horaria,
        "hora_pico": hora_pico,
        "productos_top": productos_top,
        "vendedores_top": vendedores_top,
        "formas_pago": formas_pago,
        "comparativas": comparativas,
    }


def build_live_cash_closure(
    date_str: str,
    bundle: dict[str, Any],
    formapago_label_fn: Callable[[str], str],
    is_transfer_fn: Callable[[str, str], bool],
) -> dict[str, Any]:
    """Construye la respuesta de ``/metrics/cash-closure`` desde el bundle MySQL."""
    headers = bundle.get("headers", [])
    payments = bundle.get("payments", [])
    pagos_map = _payments_map_from_bundle(payments, formapago_label_fn, is_transfer_fn)

    fp_agg: dict[str, dict[str, Any]] = {}
    if payments:
        for p in payments:
            cod = _texto(p.get("codpag"), "SIN_COD")
            raw_lbl = _texto(p.get("nombre_formapago"))
            mapped = formapago_label_fn(cod)
            nombre = mapped if mapped != cod else (raw_lbl or mapped)
            entry = fp_agg.setdefault(
                cod,
                {
                    "cod_formapago": cod,
                    "nombre": nombre,
                    "total_ventas": 0.0,
                    "vals": [],
                    "docs": set(),
                },
            )
            val = float(p.get("valpag") or 0)
            entry["total_ventas"] += val
            entry["vals"].append(val)
            entry["docs"].add((_texto(p.get("numnum")), _texto(p.get("codclas"))))
    else:
        for h in headers:
            cod = _texto(h.get("codpag"), "SIN_COD")
            entry = fp_agg.setdefault(
                cod,
                {
                    "cod_formapago": cod,
                    "nombre": formapago_label_fn(cod),
                    "total_ventas": 0.0,
                    "vals": [],
                    "docs": set(),
                },
            )
            val = float(h.get("totfven") or 0)
            entry["total_ventas"] += val
            entry["vals"].append(val)
            entry["docs"].add((_texto(h.get("numfven")), _texto(h.get("codclas"))))

    total_dia = sum(v["total_ventas"] for v in fp_agg.values())
    formas_pago = sorted(
        (
            {
                "cod_formapago": f["cod_formapago"],
                "nombre": f["nombre"],
                "total_ventas": round(f["total_ventas"], 2),
                "num_facturas": len(f["docs"]),
                "ticket_promedio": (
                    round(sum(f["vals"]) / len(f["vals"]), 2) if f["vals"] else 0.0
                ),
                "porcentaje": (
                    round((f["total_ventas"] / total_dia) * 100, 2)
                    if total_dia > 0
                    else 0.0
                ),
            }
            for f in fp_agg.values()
        ),
        key=lambda x: x["total_ventas"],
        reverse=True,
    )

    facturas: list[dict[str, Any]] = []
    for h in headers:
        num_doc = _texto(h.get("numfven"))
        cod_cls = _texto(h.get("codclas"))
        cod_fp = _texto(h.get("codpag"), "SIN_COD")
        total_inv = round(float(h.get("totfven") or 0), 2)
        det_pagos = pagos_map.get((num_doc, cod_cls), [])
        if not det_pagos:
            lbl = formapago_label_fn(cod_fp)
            det_pagos = [
                {
                    "cod_formapago": cod_fp,
                    "nombre_formapago": lbl,
                    "valor": total_inv,
                    "referencia": None,
                    "es_transferencia": is_transfer_fn(cod_fp, lbl),
                }
            ]
        if len(det_pagos) > 1:
            nombre_fp = " + ".join(p["nombre_formapago"] for p in det_pagos)
        elif cod_fp == "SIN_COD" and det_pagos:
            cod_fp = det_pagos[0]["cod_formapago"]
            nombre_fp = det_pagos[0]["nombre_formapago"]
        else:
            nombre_fp = formapago_label_fn(cod_fp)

        facturas.append(
            {
                "num_documento": num_doc,
                "cod_clase": cod_cls,
                "prefijo": _texto(h.get("prefven")) or None,
                "hora": _hora_de_ts(h.get("fecfven")),
                "cliente": _texto(h.get("clifven"), "Consumidor final"),
                "vendedor": _vendedor_de(h, bundle.get("cajeros") or {}),
                "cod_formapago": cod_fp,
                "nombre_formapago": nombre_fp,
                "total": total_inv,
                "pagos": det_pagos,
            }
        )

    top_grandes = sorted(facturas, key=lambda x: x["total"], reverse=True)[:5]
    return {
        "date": date_str,
        "total_dia": round(total_dia, 2),
        "total_facturas": len(facturas),
        "formas_pago": formas_pago,
        "facturas": facturas,
        "top_facturas_grandes": top_grandes,
    }

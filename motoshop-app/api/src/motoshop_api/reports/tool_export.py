"""Exporta a archivo el resultado de las tools de consulta del asistente.

En lugar de una plantilla por tool, recorre el JSON que la tool devolvió,
toma cada lista de registros como una tabla (heredando la etiqueta del
registro padre, por ejemplo el período) y tipifica cada columna por el nombre
del campo. Así se puede exportar lo mismo que el asistente mostró en el chat.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import date, datetime
from typing import Any

from motoshop_api.reports.generator import (
    ColumnKind,
    ReportColumn,
    ReportData,
    ReportMetric,
    ReportTable,
    clean_text,
    format_value,
)

logger = logging.getLogger(__name__)

# Tools cuyo resultado no es un dato de negocio para exportar.
NOT_EXPORTABLE_TOOLS = frozenset({
    "generate_report",
    "get_data_freshness",
    "search_business_knowledge",
})

TOOL_LABELS = {
    "get_kpis_today": "Indicadores del día",
    "get_kpis_month": "Indicadores del mes",
    "get_top_skus": "Productos más vendidos",
    "get_top_productos_periodo": "Ranking de productos vendidos",
    "get_productos_para_reponer": "Productos para reponer",
    "get_productos_catalogo": "Catálogo de productos",
    "get_dormidos": "Productos dormidos",
    "get_alerts_by_urgency": "Alertas de quiebre de stock",
    "get_vendedor_performance": "Desempeño de vendedores",
    "get_inventory_value": "Valor del inventario",
    "compare_periods": "Comparación de períodos",
    "get_abc_distribution": "Distribución ABC",
    "get_forecast_summary": "Resumen de pronóstico",
    "get_ultima_compra": "Última compra",
    "get_compras_recientes": "Compras recientes",
    "get_compras_periodo": "Compras del período",
    "get_top_compras_periodos": "Ranking de compras",
    "search_products": "Búsqueda de productos",
    "get_productos_comportamiento": "Comportamiento de productos",
    "get_top_clientes": "Mejores clientes",
    "get_inventario_por_bodega": "Inventario por bodega",
    "get_abc_xyz_distribution": "Clasificación ABC/XYZ",
    "get_cohortes_clientes": "Cohortes de clientes",
    "get_drift_alerts": "Alertas de desviación del pronóstico",
    "buscar_compras_por_proveedor": "Compras por proveedor",
    "get_producto_detalle": "Detalle de producto",
    "get_detalle_compra": "Detalle de compra",
    "analizar_compras_periodo": "Auditoría de compras",
    "evaluar_compra_planeada": "Evaluación de compra planeada",
    "get_analisis_modulo": "Análisis del negocio",
    "get_cash_closure": "Cierre de caja",
    "get_expiry_alerts": "Vencimientos de lotes",
    "get_inventario_overview": "Diagnóstico de inventario",
    "get_listado_productos": "Listado de productos",
    "get_proveedores_resumen": "Proveedores",
    "get_clientes_recurrentes": "Clientes recurrentes",
    "get_estado_pipeline": "Estado del pipeline",
    "get_vendedor_performance": "Ventas por vendedor",
}

# Claves de metadatos o de texto narrativo: nunca son columnas ni KPIs.
_SKIP_KEYS = frozenset({
    "sources", "freshness", "entity_refs", "attachments", "respuesta_fallback",
    "mensaje", "status", "error", "download_url", "summary", "expires_at",
    "lineas_pendientes", "coincidencias", "instrucciones", "prompt",
})
_WARNING_KEYS = ("advertencia", "advertencias", "limitacion", "limitaciones", "nota", "notas", "aclaracion")
_CONTEXT_HINTS = (
    "periodo", "period", "label", "etiqueta", "mes", "month", "fecha", "date", "nombre",
    "proveedor", "nit", "seccion", "section", "accion", "categoria", "documento", "clase",
    "bodega", "vendedor", "cliente", "tipo",
)

MAX_TABLES = 8
# MotoShop tiene ~6.700 productos: el listado completo debe caber en una hoja.
MAX_ROWS_PER_TABLE = 10000
MAX_METRICS = 10
_MAX_DEPTH = 5

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ].*)?$")

# Orden de clasificación: código → porcentaje → días → conteos → cantidades → dinero.
_CODE_RE = re.compile(
    r"(^|_)(nit|cod|codigo|sku|id|documento|doc|numero|telefono|celular|prefijo|clase|"
    r"barras|anio|ano|year|periodo|period|mes_label|referencia|serie|resolucion)(_|$)"
)
_PERCENT_RE = re.compile(r"(pct|porcentaje|percent|participacion|_share|tasa)")
_DAYS_RE = re.compile(r"(^|_)(dias|dia|days)(_|$)")
_COUNT_RE = re.compile(
    r"(^|_)(num|n|lineas|skus|facturas|veces|ranking|rank|posicion|count|conteo|items|"
    r"clientes|proveedores|meses|semanas|documentos|transacciones|compras_count)(_|$)"
)
_QUANTITY_RE = re.compile(
    r"(cantidad|cant_|unidades|stock|existencia|demanda|sugerid|vendid|comprad|devuelt|"
    r"pedido|cobertura_unidades|reponer)"
)
_MONEY_RE = re.compile(
    r"(valor|venta|ventas|total|monto|costo|precio|ticket|capital|utilidad|subtotal|iva|"
    r"descuento|impuesto|revenue|facturad|compra|compras|ingreso|egreso|gasto|pago|"
    r"efectivo|tarjeta|transferencia|saldo|margen_unitario|perdida|impacto|inmovilizado)"
)
_NON_ADDITIVE_MONEY_RE = re.compile(r"(unit|precio|promedio|ticket|prom_|_prom|saldo)")
_RATIO_RE = re.compile(r"(ratio|indice|rotacion|factor|score|velocidad|coef|veces_)")

_LABELS = {
    "cod_producto": "Código", "codigo": "Código", "sku": "SKU", "codprod": "Código",
    "nom_producto": "Producto", "nombre_producto": "Producto", "producto": "Producto",
    "nombre": "Nombre", "nit": "NIT", "nit_proveedor": "NIT proveedor",
    "nombre_proveedor": "Proveedor", "proveedor": "Proveedor", "nit_cliente": "NIT cliente",
    "nombre_cliente": "Cliente", "business_date": "Fecha", "fecha": "Fecha",
    "num_documento": "Documento", "cod_clase": "Clase", "num_facturas": "Facturas",
    "valor_total": "Valor total", "cantidad_total": "Cantidad total",
    "stock_actual": "Stock actual", "dias_sin_venta": "Días sin venta",
    "nombre_vendedor": "Vendedor", "nit_vendedor": "NIT vendedor",
    "cod_bodega": "Bodega", "nombre_bodega": "Bodega", "unidad_medida": "Unidad",
}
_ACCENTS = {
    "dias": "días", "dia": "día", "periodo": "período", "codigo": "código",
    "categoria": "categoría", "numero": "número", "ultima": "última", "ultimo": "último",
    "rotacion": "rotación", "accion": "acción", "facturacion": "facturación",
    "participacion": "participación", "proyeccion": "proyección", "credito": "crédito",
    "debito": "débito", "transaccion": "transacción", "transacciones": "transacciones",
    "promedio": "promedio", "analisis": "análisis", "seccion": "sección", "razon": "razón",
    "historico": "histórico", "minimo": "mínimo", "maximo": "máximo", "busqueda": "búsqueda",
}
_UPPER_WORDS = {"nit", "sku", "iva", "abc", "xyz", "abc/xyz", "cop", "id", "qr", "pos"}


def _norm_key(key: str) -> str:
    text = unicodedata.normalize("NFKD", str(key)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def humanize_key(key: str) -> str:
    norm = _norm_key(key)
    if norm in _LABELS:
        return _LABELS[norm]
    words = [w for w in norm.split("_") if w]
    if not words:
        return clean_text(key) or "Columna"
    rendered = []
    for word in words:
        if word in _UPPER_WORDS:
            rendered.append(word.upper())
        else:
            rendered.append(_ACCENTS.get(word, word))
    text = " ".join(rendered)
    return text[0].upper() + text[1:]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_date_like(value: Any) -> bool:
    return isinstance(value, (date, datetime)) or (
        isinstance(value, str) and bool(_ISO_DATE.match(value.strip()))
    )


def classify_column(key: str, values: list[Any]) -> tuple[ColumnKind, bool]:
    """Tipo de columna y si es aditiva, a partir del nombre del campo y sus valores."""
    norm = _norm_key(key)
    present = [v for v in values if v is not None and v != ""]
    if not present:
        return "text", False
    if all(_is_date_like(v) for v in present) and (
        "fecha" in norm or "date" in norm or norm in {"dia", "desde", "hasta", "corte"}
    ):
        return "date", False
    if _CODE_RE.search(norm):
        return "text", False
    if any(isinstance(v, bool) for v in present) or not all(_is_number(v) for v in present):
        return "text", False
    if _PERCENT_RE.search(norm):
        return "percent", False
    if _RATIO_RE.search(norm):
        return "number", False
    if _DAYS_RE.search(norm):
        return "integer", False
    if _COUNT_RE.search(norm):
        return "integer", False
    if _QUANTITY_RE.search(norm):
        # Las cantidades de productos distintos pueden tener unidades distintas.
        return "quantity", False
    if _MONEY_RE.search(norm):
        # "costo" o "precio" sueltos son unitarios: sumarlos no significa nada.
        unit_cost = norm.startswith("costo") and not ("total" in norm or "valor" in norm)
        return "money", not (_NON_ADDITIVE_MONEY_RE.search(norm) or unit_cost)
    return "number", False


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool, date, datetime))


def _records(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(i, dict) for i in value)


def _context_fields(item: dict) -> dict[str, Any]:
    picked: dict[str, Any] = {}
    for key, value in item.items():
        if len(picked) >= 3:
            break
        norm = _norm_key(key)
        if key in _SKIP_KEYS or not any(hint in norm for hint in _CONTEXT_HINTS):
            continue
        if isinstance(value, (str, date, datetime)) and len(str(value)) <= 80:
            picked[key] = value
    return picked


def extract_tables(result: dict) -> list[tuple[str, list[dict[str, Any]]]]:
    """Listas de registros del resultado, aplanadas con el contexto del padre."""
    tables: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    order: list[tuple[str, ...]] = []

    def add(path: tuple[str, ...], row: dict[str, Any]) -> None:
        if path not in tables:
            tables[path] = []
            order.append(path)
        if len(tables[path]) < MAX_ROWS_PER_TABLE:
            tables[path].append(row)

    def visit_dict(node: dict, path: tuple[str, ...], context: dict, depth: int) -> None:
        if depth > _MAX_DEPTH:
            return
        for key, value in node.items():
            if key in _SKIP_KEYS:
                continue
            if _records(value):
                visit_list(value, path + (key,), context, depth + 1)
            elif isinstance(value, dict):
                visit_dict(value, path + (key,), context, depth + 1)

    def visit_list(items: list[dict], path: tuple[str, ...], context: dict, depth: int) -> None:
        for item in items:
            scalars = {
                k: v for k, v in item.items() if k not in _SKIP_KEYS and _scalar(v)
            }
            nested = {
                k: v for k, v in item.items()
                if k not in _SKIP_KEYS and (_records(v) or isinstance(v, dict))
            }
            if nested and depth <= _MAX_DEPTH:
                child_context = {**context, **_context_fields(item)}
                for key, value in nested.items():
                    if _records(value):
                        visit_list(value, path + (key,), child_context, depth + 1)
                    else:
                        visit_dict(value, path + (key,), child_context, depth + 1)
            add(path, {**context, **scalars})

    visit_dict(result, (), {}, 0)

    named: list[tuple[str, list[dict[str, Any]]]] = []
    used: set[str] = set()
    for path in order:
        rows = tables[path]
        # Una lista padre cuyas filas solo tienen etiquetas (sin cifras) no aporta.
        if not any(_is_number(v) and not isinstance(v, bool) for row in rows for v in row.values()) and len(order) > 1:
            continue
        name = humanize_key(path[-1])
        if name.lower() in used and len(path) > 1:
            name = f"{humanize_key(path[-2])} - {name}"
        used.add(name.lower())
        named.append((name, rows))
    named.sort(key=lambda item: len(item[1]) <= 1)
    return named[:MAX_TABLES]


def table_from_records(name: str, records: list[dict[str, Any]]) -> ReportTable:
    keys: list[str] = []
    for record in records:
        for key in record:
            if key not in keys:
                keys.append(key)
    columns = []
    for key in keys:
        kind, additive = classify_column(key, [r.get(key) for r in records])
        columns.append(ReportColumn(humanize_key(key), kind, additive))
    rows = [[record.get(key) for key in keys] for record in records]
    return ReportTable(name=name, columns=columns, rows=rows, title=name)


def extract_metrics(result: dict) -> dict[str, ReportMetric]:
    """Cifras sueltas del resultado (primer nivel y un nivel de resumen)."""
    metrics: dict[str, ReportMetric] = {}

    def take(node: dict, prefix: str = "") -> None:
        for key, value in node.items():
            if len(metrics) >= MAX_METRICS or key in _SKIP_KEYS:
                continue
            norm = _norm_key(key)
            if any(norm.startswith(w) for w in _WARNING_KEYS):
                continue
            if isinstance(value, bool):
                continue
            if _is_number(value) or (isinstance(value, str) and 0 < len(value) <= 60) or isinstance(value, (date, datetime)):
                kind, _ = classify_column(key, [value])
                label = humanize_key(key) if not prefix else f"{prefix} · {humanize_key(key)}"
                metrics[label] = ReportMetric(value, kind)

    take(result)
    for key, value in result.items():
        if key not in _SKIP_KEYS and isinstance(value, dict) and not _records(value):
            take(value, humanize_key(key))
    return metrics


def extract_warnings(result: Any) -> list[str]:
    found: list[str] = []

    def visit(node: Any, depth: int) -> None:
        if depth > 3 or len(found) >= 10:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                norm = _norm_key(key)
                if any(norm.startswith(w) for w in _WARNING_KEYS):
                    if isinstance(value, str) and value.strip():
                        found.append(clean_text(value))
                    elif isinstance(value, list):
                        found.extend(clean_text(v) for v in value if isinstance(v, str) and v.strip())
                elif isinstance(value, dict):
                    visit(value, depth + 1)

    visit(result, 0)
    return list(dict.fromkeys(found))[:10]


def _freshness_note(results: list[tuple[str, dict, dict]]) -> str:
    cuts: list[str] = []
    for _, _, result in results:
        for item in result.get("freshness", []) or []:
            if isinstance(item, dict) and item.get("cutoff_at"):
                label = f"{item.get('domain', 'datos')}: {item.get('cutoff_at')}"
                if label not in cuts:
                    cuts.append(label)
    return ", ".join(cuts)


def _args_note(args: dict) -> str:
    shown = {k: v for k, v in (args or {}).items() if v not in (None, "", [], {})}
    if not shown:
        return "sin filtros (valores por defecto)"
    return json.dumps(shown, ensure_ascii=False, default=str)[:600]


def exportable_result(tool_name: str, result: Any) -> bool:
    if tool_name in NOT_EXPORTABLE_TOOLS or not isinstance(result, dict):
        return False
    if result.get("error") or result.get("status") in {"needs_clarification", "unavailable"}:
        return False
    return bool(extract_tables(result)) or bool(extract_metrics(result))


def build_report(
    results: list[tuple[str, dict, dict]],
    *,
    tenant_name: str,
    brand_color: str = "#7B1818",
    title: str | None = None,
) -> ReportData | None:
    """Arma un reporte con una hoja por tabla de cada resultado exportable."""
    usable = [(name, args, result) for name, args, result in results if exportable_result(name, result)]
    if not usable:
        return None
    multiple = len(usable) > 1
    tables: list[ReportTable] = []
    notes: list[tuple[str, str]] = []
    for tool_name, args, result in usable:
        label = TOOL_LABELS.get(tool_name, humanize_key(tool_name))
        for table_name, records in extract_tables(result):
            table = table_from_records(table_name, records)
            if multiple:
                table.name = f"{label} - {table_name}"
                table.title = table.name
            tables.append(table)
        notes.append((f"Consulta: {label}", _args_note(args)))
        for warning in extract_warnings(result):
            notes.append(("Advertencia", warning))

    report_title = title or " + ".join(
        dict.fromkeys(TOOL_LABELS.get(n, humanize_key(n)) for n, _, _ in usable)
    )
    generated_at = datetime.now().strftime("%d/%m/%Y %H:%M")
    cutoffs = _freshness_note(usable)
    subtitle = (f"Datos al corte: {cutoffs} · " if cutoffs else "") + f"Generado el {generated_at}"
    metrics = extract_metrics(usable[0][2]) if not multiple else {}

    if tables:
        main, extra = tables[0], tables[1:]
    else:
        # Solo cifras sueltas: se muestran como tabla de dos columnas.
        main = ReportTable(
            name="Resumen",
            columns=[ReportColumn("Indicador", "text"), ReportColumn("Valor", "text")],
            rows=[[label, format_value(m.value, m.kind)] for label, m in metrics.items()],
        )
        extra, metrics = [], {}
    for table in tables:
        notes.append(("Filas", f"{table.name}: {len(table.rows)}"))
        if len(table.rows) >= MAX_ROWS_PER_TABLE:
            notes.append(("Advertencia", f"{table.name} se limitó a {MAX_ROWS_PER_TABLE} filas."))
    if cutoffs:
        notes.append(("Cortes por dominio", cutoffs))
    notes.append((
        "Cómo se armó",
        "Mismos datos que el asistente consultó para responder en el chat. Las cantidades "
        "de productos distintos no se totalizan porque pueden tener unidades distintas.",
    ))

    return ReportData(
        title=report_title,
        subtitle=subtitle,
        tenant_name=tenant_name,
        brand_color=brand_color,
        columns=main.columns,
        rows=main.rows,
        summary_metrics=metrics,
        sheet_name=main.name,
        extra_tables=extra,
        notes=notes,
    )


def _slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", ascii_text.lower()).strip("_")[:50] or "reporte"


_MIME = {
    "excel": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "pdf": ("pdf", "application/pdf"),
    "word": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
}


def export_tool_results(
    results: list[tuple[str, dict, dict]],
    *,
    fmt: str,
    tenant_id: str,
    user_id: str,
    title: str | None = None,
) -> dict | None:
    """Genera y guarda el archivo; devuelve el mismo contrato que generate_report."""
    from motoshop_api.reports.generator import generate_excel, generate_pdf, generate_word
    from motoshop_api.reports.storage import get_report_storage
    from motoshop_api.tenants import get_tenant_config

    fmt = fmt if fmt in _MIME else "excel"
    config = get_tenant_config(tenant_id)
    tenant_name = config.nombre if config else tenant_id.capitalize()
    brand_color = config.color_brand if config and getattr(config, "color_brand", None) else "#7B1818"
    report = build_report(results, tenant_name=tenant_name, brand_color=brand_color, title=title)
    if report is None:
        return None

    generator = {"excel": generate_excel, "pdf": generate_pdf, "word": generate_word}[fmt]
    data = generator(report)
    extension, mime_type = _MIME[fmt]
    stamp = datetime.now().strftime("%Y_%m_%d_%H%M")
    filename = f"{_slug(report.title)}_{tenant_id}_{stamp}.{extension}"
    rec = get_report_storage().save_report(data, filename, mime_type, tenant_id, user_id)

    first_args = next((args for _, args, _ in results if isinstance(args, dict)), {}) or {}
    records = len(report.rows) + sum(len(t.rows) for t in report.extra_tables)
    return {
        "status": "success",
        "format": fmt,
        "filename": rec.filename,
        "download_url": rec.download_url,
        "file_size_kb": round(rec.file_size / 1024, 1),
        "records_count": records,
        "sheets": 1 + len(report.extra_tables),
        "date_from": first_args.get("date_from") or first_args.get("fecha_inicio"),
        "date_to": first_args.get("date_to") or first_args.get("fecha_fin"),
        "period_label": report.subtitle,
        "expires_at": rec.expires_at_iso,
    }

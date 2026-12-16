"""Asistente v4 (`respaldo_datos`): respuesta con los datos cuando el modelo falla.

Si el proveedor de lenguaje se cae después de que las herramientas ya trajeron
datos, mostrar esos datos tal cual sirve más que «el proveedor no está
disponible». No se interpreta nada: solo cifras sueltas y las primeras filas de
cada tabla, con las mismas etiquetas que usan los archivos exportados.
"""

from __future__ import annotations

from typing import Any

MAX_TOOLS = 3
MAX_TABLES_PER_TOOL = 2
MAX_ROWS = 10
MAX_COLUMNS = 6
MAX_METRICS = 8

HEADER = (
    "El servicio de lenguaje no respondió a tiempo, así que no pude analizar la "
    "consulta. Estos son los datos que alcancé a traer, sin interpretación:"
)
FOOTER = "Podés repetir la pregunta en un momento para recibir el análisis completo."


def _thousands(value: float, decimals: int) -> str:
    text = f"{value:,.{decimals}f}"
    return text.replace(",", "§").replace(".", ",").replace("§", ".")


def format_value(value: Any, kind: str) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value).replace("|", "/").replace("\n", " ").strip()[:60]
    if kind == "money":
        return f"${_thousands(round(value), 0)}"
    if kind == "percent":
        return f"{_thousands(value, 1)} %"
    if kind == "integer" or (isinstance(value, int)):
        return _thousands(value, 0)
    if float(value).is_integer():
        return _thousands(value, 0)
    return _thousands(value, 2)


def _columns(rows: list[dict[str, Any]]) -> list[str]:
    from motoshop_api.reports.tool_export import classify_column

    keys: list[str] = []
    for row in rows:
        for key in row:
            if key not in keys:
                keys.append(key)
    text_keys = [
        k for k in keys if classify_column(k, [r.get(k) for r in rows])[0] in {"text", "date"}
    ]
    numeric_keys = [k for k in keys if k not in text_keys]
    # Dos columnas de etiqueta (nombre, código) y el resto cifras.
    chosen = text_keys[:2] + numeric_keys[: MAX_COLUMNS - min(2, len(text_keys))]
    return [k for k in keys if k in chosen]


def _table(rows: list[dict[str, Any]]) -> str:
    from motoshop_api.reports.tool_export import classify_column, humanize_key

    keys = _columns(rows)
    if not keys:
        return ""
    kinds = {k: classify_column(k, [r.get(k) for r in rows])[0] for k in keys}
    lines = [
        "| " + " | ".join(humanize_key(k) for k in keys) + " |",
        "|" + "|".join("---" for _ in keys) + "|",
    ]
    for row in rows[:MAX_ROWS]:
        lines.append("| " + " | ".join(format_value(row.get(k), kinds[k]) for k in keys) + " |")
    if len(rows) > MAX_ROWS:
        lines.append(f"\n_(y {len(rows) - MAX_ROWS} filas más)_")
    return "\n".join(lines)


def data_fallback_text(results: list[tuple[str, dict, Any]]) -> str:
    """Texto con los datos de las herramientas del turno, o "" si no hay datos."""
    from motoshop_api.reports.tool_export import (
        TOOL_LABELS,
        exportable_result,
        extract_metrics,
        extract_tables,
        humanize_key,
    )

    sections: list[str] = []
    seen: set[str] = set()
    for name, _args, result in results:
        if len(sections) >= MAX_TOOLS:
            break
        try:
            if not exportable_result(name, result):
                continue
            tables = extract_tables(result)[:MAX_TABLES_PER_TOOL]
            metrics = extract_metrics(result)
        except Exception:  # noqa: BLE001 - un resultado raro no tumba el respaldo
            continue
        parts: list[str] = []
        metric_lines = [
            f"- {label}: {format_value(metric.value, metric.kind)}"
            for label, metric in list(metrics.items())[:MAX_METRICS]
        ]
        if metric_lines:
            parts.append("\n".join(metric_lines))
        for table_name, rows in tables:
            if not rows:
                continue
            rendered = _table(rows)
            if rendered:
                parts.append(f"_{table_name}_\n\n{rendered}" if len(tables) > 1 else rendered)
        if not parts:
            continue
        label = TOOL_LABELS.get(name) or humanize_key(name.removeprefix("get_"))
        block = f"**{label}**\n\n" + "\n\n".join(parts)
        if block in seen:
            continue
        seen.add(block)
        sections.append(block)
    if not sections:
        return ""
    return "\n\n".join([HEADER, *sections, FOOTER])

"""Consulta SQL de solo lectura para preguntas que ninguna herramienta cubre.

Apagada por defecto (interruptor `sql_lectura`, nunca incluido en "all").
Las reglas de permisos por negocio y rol siguen pendientes por decisión del
dueño; lo que sí se exige aquí es seguridad técnica:

1. La valida el analizador de DuckDB (`json_serialize_sql`), no expresiones
   regulares: solo acepta UNA sentencia SELECT (DuckDB se niega a serializar
   INSERT, UPDATE, DELETE, CREATE, COPY, ATTACH, PRAGMA, SET...).
2. Se recorre el árbol: toda tabla leída debe ser una vista/tabla silver_ o
   gold_ que exista o un CTE de la misma consulta. Se rechazan funciones de
   tabla (read_csv, read_parquet, glob, query...), lecturas de archivos por
   nombre ('x.csv') y funciones de sistema (getenv, current_setting...).
3. Se ejecuta envuelta en un LIMIT, en un cursor propio, con tiempo máximo
   (interrupt) y el resultado se recorta en filas y caracteres.
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

MAX_ROWS = 200
MAX_SQL_CHARS = 4000
TIMEOUT_SECONDS = 8.0
ALLOWED_PREFIXES = ("silver_", "gold_")

_FORBIDDEN_FUNCTIONS = re.compile(
    r"^(?:read_\w+|\w+_scan|glob|sniff_csv|query|query_table|getenv|current_setting|"
    r"pragma_\w+|duckdb_\w+|which_secret|load_extension|install_extension|"
    r"export_\w+|copy_\w+|system|shell|http_\w+|httpfs_\w+|from_json_file|getvariable|"
    # Generadores: con ellos una consulta corta produce miles de millones de filas.
    r"range|generate_series|repeat|unnest|list_resize|array_resize|repeat_row)$",
    re.IGNORECASE,
)
_QUERY_NODES = {"SELECT_NODE", "SET_OPERATION_NODE", "CTE_NODE", "RECURSIVE_CTE_NODE"}
_SAFE_REFS = {"BASE_TABLE", "JOIN", "SUBQUERY", "EXPRESSION_LIST", "EMPTY"}
MAX_CELL_CHARS = 500
MAX_RESULT_CHARS = 60_000


class SQLRejected(ValueError):
    """La consulta no pasó la validación; el mensaje se le muestra al modelo."""


def allowed_tables(con) -> dict[str, list[str]]:
    rows = con.execute(
        """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = 'main'
        ORDER BY table_name, ordinal_position
        """
    ).fetchall()
    tables: dict[str, list[str]] = {}
    for table, column in rows:
        if str(table).lower().startswith(ALLOWED_PREFIXES):
            tables.setdefault(str(table), []).append(str(column))
    return tables


class _Scan:
    """Recorre el árbol resolviendo los CTE con su alcance, como DuckDB.

    Un nombre es CTE solo dentro de la consulta que lo define (y de sus
    subconsultas), y un CTE no se ve a sí mismo: en `WITH t AS (SELECT * FROM t)`
    el `t` de adentro es la tabla real. Una referencia calificada (`main.t`)
    nunca es un CTE. Solo se aceptan referencias de tabla conocidas (tabla,
    join, subconsulta, VALUES): SHOW, DESCRIBE, PIVOT, funciones de tabla o
    cualquier tipo nuevo se rechazan, igual que los CTE recursivos.
    """

    def __init__(self) -> None:
        self.tables: list[tuple[str, str, str, bool]] = []  # catálogo, esquema, nombre, es_cte
        self.functions: list[str] = []
        self.rejected: list[str] = []

    def query(self, node: Any, scope: frozenset[str]) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "RECURSIVE_CTE_NODE":
            self.rejected.append("CTE recursivo")
            return
        inner = set(scope)
        for item in (node.get("cte_map") or {}).get("map") or []:
            if not isinstance(item, dict):
                continue
            self.any((item.get("value") or {}).get("query"), frozenset(inner))
            if item.get("key"):
                inner.add(str(item["key"]).lower())
        visible = frozenset(inner)
        for key, value in node.items():
            if key == "cte_map":
                continue
            if key == "from_table":
                self.ref(value, visible)
            else:
                self.any(value, visible)

    def ref(self, ref: Any, scope: frozenset[str]) -> None:
        if not isinstance(ref, dict):
            return
        kind = ref.get("type")
        if not isinstance(kind, str) or kind not in _SAFE_REFS:
            self.rejected.append(str(kind))
            return
        if kind == "BASE_TABLE":
            catalog = str(ref.get("catalog_name") or "")
            schema = str(ref.get("schema_name") or "")
            name = str(ref.get("table_name") or "")
            is_cte = not catalog and not schema and name.lower() in scope
            self.tables.append((catalog, schema, name, is_cte))
        elif kind == "JOIN":
            self.ref(ref.get("left"), scope)
            self.ref(ref.get("right"), scope)
            for key, value in ref.items():
                if key not in {"left", "right"}:
                    self.any(value, scope)
        else:  # SUBQUERY, EXPRESSION_LIST, EMPTY
            for value in ref.values():
                self.any(value, scope)

    def any(self, node: Any, scope: frozenset[str]) -> None:
        if isinstance(node, list):
            for value in node:
                self.any(value, scope)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if isinstance(kind, str) and kind in _QUERY_NODES:
            self.query(node, scope)
            return
        if kind == "TABLE_FUNCTION":
            self.rejected.append("TABLE_FUNCTION")
            return
        if node.get("class") == "FUNCTION" and node.get("function_name"):
            self.functions.append(str(node["function_name"]))
        for key, value in node.items():
            if key == "from_table":
                self.ref(value, scope)
            else:
                self.any(value, scope)


def validate_sql(con, sql: str, tables: dict[str, list[str]] | None = None) -> str:
    """Devuelve la consulta limpia o lanza SQLRejected con el motivo."""
    text = str(sql or "").strip().rstrip(";").strip()
    if not text:
        raise SQLRejected("La consulta está vacía.")
    if len(text) > MAX_SQL_CHARS:
        raise SQLRejected(f"La consulta supera {MAX_SQL_CHARS} caracteres.")
    raw = con.execute("SELECT json_serialize_sql(?)", [text]).fetchone()[0]
    parsed = json.loads(raw)
    if parsed.get("error"):
        message = str(parsed.get("error_message") or "consulta inválida")
        if "Only SELECT" in message:
            raise SQLRejected("Solo se permiten consultas SELECT de lectura.")
        raise SQLRejected(f"La consulta no es SQL válido: {message[:200]}")
    statements = parsed.get("statements") or []
    if len(statements) != 1:
        raise SQLRejected("Envía una sola consulta SELECT, sin punto y coma intermedio.")
    scan = _Scan()
    scan.query(statements[0].get("node"), frozenset())
    if scan.rejected:
        raise SQLRejected(
            "Solo se permiten SELECT sobre tablas, joins, subconsultas y CTE no recursivos "
            f"(no se permite: {', '.join(sorted(set(scan.rejected)))})."
        )
    bad_functions = sorted({f for f in scan.functions if _FORBIDDEN_FUNCTIONS.match(f)})
    if bad_functions:
        raise SQLRejected(f"Funciones no permitidas: {', '.join(bad_functions)}.")
    allowed = {name.lower() for name in (tables if tables is not None else allowed_tables(con))}
    real_tables = 0
    for catalog, schema, table, is_cte in scan.tables:
        if is_cte:
            continue
        if catalog or (schema and schema.lower() != "main"):
            raise SQLRejected("No se permite leer otras bases o esquemas.")
        if re.search(r"[./\\:'\"]", table):
            raise SQLRejected("No se permite leer archivos.")
        if table.lower() not in allowed:
            raise SQLRejected(
                f"Tabla no permitida o inexistente: {table}. Usa describir_tablas_sql "
                "para ver las tablas silver_/gold_ disponibles."
            )
        real_tables += 1
    if not real_tables:
        raise SQLRejected("La consulta debe leer al menos una tabla silver_ o gold_.")
    return text


def run_readonly_sql(con, sql: str, *, max_rows: int = MAX_ROWS,
                     timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    cursor = con.cursor()
    try:
        text = validate_sql(cursor, sql)
        limit = max(1, min(int(max_rows), MAX_ROWS))
        # Saltos de línea: un comentario `--` al final no se come el paréntesis.
        wrapped = f"SELECT * FROM (\n{text}\n) AS consulta LIMIT {limit + 1}"
        timer = threading.Timer(timeout, cursor.interrupt)
        started = time.monotonic()
        timer.start()
        try:
            relation = cursor.execute(wrapped)
            columns = [d[0] for d in relation.description or []]
            rows = relation.fetchall()
        except Exception as exc:  # noqa: BLE001 - el motivo vuelve al modelo
            if time.monotonic() - started >= timeout:
                raise SQLRejected(f"La consulta tardó más de {timeout:.0f} s; acótala.") from exc
            raise SQLRejected(f"Error al ejecutar: {str(exc)[:240]}") from exc
        finally:
            timer.cancel()
    finally:
        cursor.close()
    truncated = len(rows) > limit
    rows = rows[:limit]

    def plain(value: Any) -> Any:
        if value is None or isinstance(value, (int, float, bool)):
            return value
        text_value = str(value)
        return text_value if len(text_value) <= MAX_CELL_CHARS else text_value[:MAX_CELL_CHARS] + "…"

    out_rows: list[dict[str, Any]] = []
    used = 0
    for row in rows:
        item = dict(zip(columns, (plain(v) for v in row), strict=False))
        used += len(json.dumps(item, ensure_ascii=False, default=str))
        if used > MAX_RESULT_CHARS:
            truncated = True
            break
        out_rows.append(item)

    return {
        "columnas": columns,
        "filas": out_rows,
        "total_filas": len(out_rows),
        "recortado": truncated,
        "sql": text,
        "advertencia": (
            "Consulta generada por el asistente: verifica que filtre anuladas "
            "(estado_documento <> 'A') y el período correcto antes de concluir."
        ),
    }


SQL_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "describir_tablas_sql",
            "description": (
                "Lista las tablas silver_/gold_ disponibles para consultar_datos_sql y sus "
                "columnas. Úsala solo antes de consultar_datos_sql."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tablas": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Opcional: solo estas tablas.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consultar_datos_sql",
            "description": (
                "ÚLTIMO RECURSO: ejecuta una consulta SELECT de solo lectura (DuckDB) sobre "
                "tablas silver_/gold_ cuando NINGUNA otra herramienta responde la pregunta. "
                "Una sola sentencia, sin archivos ni funciones de sistema, máximo 200 filas. "
                "Filtra documentos anulados (estado_documento <> 'A'). Explica en la "
                "respuesta que el dato salió de una consulta personalizada."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Consulta SELECT o WITH ... SELECT."},
                    "motivo": {
                        "type": "string",
                        "description": "Por qué ninguna herramienta existente sirve.",
                    },
                },
                "required": ["sql", "motivo"],
            },
        },
    },
]
SQL_TOOL_NAMES = frozenset(d["function"]["name"] for d in SQL_TOOL_DEFINITIONS)

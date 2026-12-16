"""Límites del loop del agente que hace cumplir el código, no el prompt.

"Un límite que solo se le pide respetar al modelo no es un límite." Este
módulo concentra lo que antes era prosa en el prompt:

- una llamada idéntica (misma tool y mismos argumentos) no se ejecuta dos
  veces en el mismo turno;
- cada tool tiene un tope de llamadas por turno, con una pista de qué usar;
- los resultados largos se recortan antes de llegar al modelo (el archivo
  exportado sigue usando el resultado completo);
- los errores de tools llegan al modelo con un contrato fijo
  `{error, error_kind, hint, retryable}` y, si aplica, `siguiente_tool`.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

# Tope de llamadas por tool y por turno. Los datos reales mostraron hasta 28
# fichas de producto en un turno y búsquedas repetidas que agotaban el plazo
# de 60 s; para varios productos existe la tool por lotes.
TOOL_CALL_CAPS: dict[str, int] = {
    "get_producto_detalle": 3,
    "search_products": 3,
    "get_detalle_compra": 4,
}
DEFAULT_TOOL_CAP = 4
# Recorte del resultado que ve el modelo (~4.500 tokens). Las tools de listas
# largas (catálogo, reposición, inventario) ya paginan; esto protege el resto.
MAX_TOOL_RESULT_CHARS = 16_000
MAX_TRACE_ARGS_CHARS = 1_000

ERROR_KINDS: dict[str, dict[str, Any]] = {
    "tool_no_habilitada": {
        "hint": "Esa tool no está disponible para este usuario. Usá otra de tu lista o decile "
        "al usuario que no tenés acceso a ese dato.",
        "retryable": False,
    },
    "tool_inexistente": {
        "hint": "Esa tool no existe. Elegí una de las tools de tu lista.",
        "retryable": False,
    },
    "argumento_invalido": {
        "hint": "Corregí los argumentos según el mensaje y los parámetros válidos; no repitas "
        "la misma llamada.",
        "retryable": True,
    },
    "producto_no_encontrado": {
        "hint": "Buscá el producto por nombre con search_products y usá el código exacto que "
        "devuelva. Si hay varias coincidencias, preguntale al usuario cuál es.",
        "retryable": True,
    },
    "datos_no_listos": {
        "hint": "Ese dato no está cargado para esta empresa. Decíselo al usuario y respondé con "
        "lo que sí tengas; no reintentes.",
        "retryable": False,
    },
    "falla_interna": {
        "hint": "La consulta falló por un error interno. No la repitas: respondé con lo que ya "
        "tenés y aclarale al usuario qué dato no pudiste obtener.",
        "retryable": False,
    },
    "llamada_repetida": {
        "hint": "Ya hiciste esta misma llamada en este turno y su resultado está arriba. Usalo "
        "para responder.",
        "retryable": False,
    },
    "tope_por_tool": {
        "hint": "Llegaste al tope de llamadas de esta tool en el turno. Respondé con lo que ya "
        "tenés o usá la tool sugerida.",
        "retryable": False,
    },
}


def error_payload(kind: str, message: str, **extra: Any) -> dict[str, Any]:
    spec = ERROR_KINDS[kind]
    payload = {
        "error": message,
        "error_kind": kind,
        "hint": extra.pop("hint", None) or spec["hint"],
        "retryable": spec["retryable"],
    }
    payload.update({key: value for key, value in extra.items() if value is not None})
    return payload


def _call_key(name: str, args: dict) -> str:
    return f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"


def _valid_params(name: str, tool_defs: list[dict]) -> list[str]:
    for item in tool_defs:
        function = item.get("function", {})
        if function.get("name") == name:
            return sorted((function.get("parameters") or {}).get("properties", {}))
    return []


def classify_tool_error(
    name: str,
    result: Any,
    *,
    last_error: dict | None,
    tool_defs: list[dict],
) -> dict[str, Any] | None:
    """Contrato para el modelo a partir del resultado crudo del ejecutor.

    Devuelve None si el resultado no es un error. No toca el resultado que se
    guarda o se exporta: solo lo que el modelo lee.
    """
    if not isinstance(result, dict) or not isinstance(result.get("error"), str):
        return None
    if result.get("error_kind"):
        return None  # ya viene con contrato
    message = result["error"]
    error_type = (last_error or {}).get("type")
    if message == "Tool not allowed for this tenant":
        return error_payload("tool_no_habilitada", message)
    if message.startswith("Tool '") and message.endswith("' not found"):
        return error_payload("tool_inexistente", message)
    if message == "Tool execution failed":
        if error_type == "ArgumentError":
            params = _valid_params(name, tool_defs)
            return error_payload(
                "argumento_invalido",
                "La tool rechazó los argumentos enviados.",
                hint=(
                    f"Parámetros válidos de {name}: {', '.join(params) or 'ninguno'}. "
                    "Usá solo esos nombres; no repitas la misma llamada."
                ),
            )
        if error_type and ("Catalog" in error_type or "NotFound" in error_type):
            return error_payload("datos_no_listos", message)
        return error_payload("falla_interna", message)
    if "no encontrado" in message.lower() or "no existe" in message.lower():
        return error_payload("producto_no_encontrado", message)
    return error_payload("argumento_invalido", message)


def shrink_for_model(value: Any, max_chars: int = MAX_TOOL_RESULT_CHARS) -> tuple[Any, bool]:
    """Recorta listas largas para que el resultado quepa en `max_chars`.

    Mantiene JSON válido: acorta la lista más larga (de primer o segundo nivel)
    y deja `_recorte` con cuántas filas se muestran del total.
    """
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars or not isinstance(value, dict):
        return value, False
    trimmed = json.loads(text)
    notes: list[dict[str, Any]] = []
    for _ in range(12):
        lists: list[tuple[int, dict, str]] = []
        for key, item in trimmed.items():
            if isinstance(item, list) and len(item) > 1:
                lists.append((len(json.dumps(item, ensure_ascii=False, default=str)), trimmed, key))
            elif isinstance(item, dict):
                for sub_key, sub_item in item.items():
                    if isinstance(sub_item, list) and len(sub_item) > 1:
                        size = len(json.dumps(sub_item, ensure_ascii=False, default=str))
                        lists.append((size, item, sub_key))
        if not lists:
            break
        _, parent, key = max(lists, key=lambda entry: entry[0])
        rows = parent[key]
        total = next((note["total"] for note in notes if note["campo"] == key), len(rows))
        keep = max(1, len(rows) // 2)
        parent[key] = rows[:keep]
        notes = [note for note in notes if note["campo"] != key]
        notes.append({"campo": key, "mostrados": keep, "total": total})
        trimmed["_recorte"] = {
            "listas": notes,
            "nota": "Resultado recortado para el modelo. Decile al usuario cuántas filas hay en "
            "total; si pide un archivo, el sistema exporta el resultado completo.",
        }
        if len(json.dumps(trimmed, ensure_ascii=False, default=str)) <= max_chars:
            return trimmed, True
    text = json.dumps(trimmed, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return trimmed, True
    return {
        "_recorte": {"nota": "Resultado demasiado largo; se muestra el comienzo."},
        "resultado_parcial": text[:max_chars],
    }, True


class ToolCallGuard:
    """Estado de un turno: llamadas vistas, conteo por tool y códigos pedidos."""

    def __init__(self, available_tools: set[str]) -> None:
        self.available = available_tools
        self.seen: set[str] = set()
        self.counts: Counter[str] = Counter()
        self.product_codes: list[str] = []
        self.blocked_repeated = 0
        self.blocked_cap = 0

    def check(self, name: str, args: dict) -> dict[str, Any] | None:
        """Devuelve el payload de bloqueo, o None si la llamada puede ejecutarse."""
        key = _call_key(name, args)
        if name == "get_producto_detalle" and args.get("codigo"):
            code = str(args["codigo"]).strip()
            if code and code not in self.product_codes:
                self.product_codes.append(code)
        if key in self.seen:
            self.blocked_repeated += 1
            return error_payload("llamada_repetida", f"Llamada repetida a {name}.")
        cap = TOOL_CALL_CAPS.get(name, DEFAULT_TOOL_CAP)
        if self.counts[name] >= cap:
            self.blocked_cap += 1
            return self._cap_payload(name, cap)
        self.seen.add(key)
        self.counts[name] += 1
        return None

    def _cap_payload(self, name: str, cap: int) -> dict[str, Any]:
        message = f"Tope de {cap} llamadas a {name} por turno."
        if name == "get_producto_detalle" and "get_productos_comportamiento" in self.available:
            return error_payload(
                "tope_por_tool",
                message,
                hint="Para varios productos usá get_productos_comportamiento con la lista de "
                "códigos en una sola llamada.",
                siguiente_tool="get_productos_comportamiento",
                siguiente_args={"skus": self.product_codes[:20]},
            )
        if name == "get_detalle_compra":
            alternative = next(
                (tool for tool in ("analizar_compras_periodo", "get_compras_periodo")
                 if tool in self.available),
                None,
            )
            if alternative:
                return error_payload(
                    "tope_por_tool",
                    message,
                    hint=f"Para revisar varias compras usá {alternative} con el período en una "
                    "sola llamada.",
                    siguiente_tool=alternative,
                )
        return error_payload("tope_por_tool", message)


def trace_args(args: dict) -> Any:
    text = json.dumps(args, ensure_ascii=False, default=str)
    if len(text) <= MAX_TRACE_ARGS_CHARS:
        return args
    return {"_truncado": text[:MAX_TRACE_ARGS_CHARS]}

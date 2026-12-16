"""Interruptores del asistente (v3 y v4) y versión registrada en cada traza.

Cada mejora v3 entra apagada: el despliegue no cambia lo que ven los negocios
hasta que la comparación v2 contra v3 en los nodos diga que mejora. Se
encienden por negocio en tenants.yaml (`agent.v3`) o en todo el nodo con la
variable ASSISTANT_V3; la variable manda sobre el archivo.

    ASSISTANT_V3=all                      todas las seguras (no incluye sql_lectura)
    ASSISTANT_V3=definiciones,ejemplos    solo esas
    ASSISTANT_V3=none                     ninguna (v2)
    ASSISTANT_V3=all,sql_lectura          todas, más la consulta SQL de solo lectura
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable

ASSISTANT_VERSION = "4.0.0"

# Orden estable: es el que queda en la traza.
SAFE_FEATURES = (
    "definiciones",       # diccionario de métricas recuperado al prompt
    "conocimiento",       # base de conocimiento por secciones (search_business_knowledge)
    "ejemplos",           # ejemplos pregunta -> herramienta recuperados al prompt
    "seleccion_tools",    # solo las herramientas relevantes, no las 40
    "productos_hibrido",  # búsqueda de productos con sinónimos, atributos y RRF
    "seguimientos",       # reescritura de preguntas de seguimiento ("¿y de ATMOPEL?")
    "planificador",       # plan para preguntas compuestas o de "por qué"
    "modelo_analisis",    # modelo más fuerte para análisis (requiere ASSISTANT_ANALYSIS_MODEL)
    # v4
    "reintento_modelo",   # reintenta una vez una caída rápida del proveedor antes del respaldo
    "respaldo_datos",     # si el modelo falla tras traer datos, los muestra en vez de fallar
    "familias_tools",     # con seleccion_tools: ofrece la familia entera de la tool elegida
    "verificar_cifras",   # una revisión si quedan cifras que no salen de los datos ni de cuentas
)
# Ejecuta SQL escrito por el modelo: nunca entra con "all", hay que nombrarla.
EXPLICIT_FEATURES = ("sql_lectura",)
ALL_FEATURES = SAFE_FEATURES + EXPLICIT_FEATURES


def parse_features(value: str | Iterable[str] | bool | None) -> frozenset[str]:
    if value is None or value is False:
        return frozenset()
    if value is True:
        return frozenset(SAFE_FEATURES)
    items = value.split(",") if isinstance(value, str) else list(value)
    selected: set[str] = set()
    for raw in items:
        item = str(raw).strip().lower()
        if not item or item in {"none", "off", "v2", "0", "false"}:
            continue
        if item in {"all", "v3", "on", "1", "true"}:
            selected.update(SAFE_FEATURES)
        elif item in ALL_FEATURES:
            selected.add(item)
    return frozenset(selected)


def resolve_features(tenant_id: str, override: str | Iterable[str] | None = None) -> frozenset[str]:
    """Interruptores vigentes: override (evals) > ASSISTANT_V3 > tenants.yaml."""
    if override is not None:
        return parse_features(override)
    env_value = os.environ.get("ASSISTANT_V3")
    if env_value is not None and env_value.strip():
        return parse_features(env_value)
    try:
        from motoshop_api.tenants import get_tenant_config

        config = get_tenant_config(tenant_id)
    except Exception:  # noqa: BLE001 - sin config, v2
        return frozenset()
    agent = getattr(config, "agent", None) if config else None
    return parse_features(getattr(agent, "v3", None))


def ordered(features: Iterable[str]) -> list[str]:
    present = set(features)
    return [name for name in ALL_FEATURES if name in present]


def short_hash(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def tools_version(tool_defs: list[dict]) -> str:
    """Huella del contrato de tools: nombres, descripciones y parámetros."""
    return short_hash(
        [
            [
                item.get("function", {}).get("name"),
                item.get("function", {}).get("description"),
                item.get("function", {}).get("parameters"),
            ]
            for item in sorted(tool_defs, key=lambda d: d.get("function", {}).get("name", ""))
        ]
    )

"""Capa semántica: el diccionario de métricas recuperado a cada pregunta.

Problema que resuelve: "margen", "utilidad", "rotación" o "cobertura" tienen
una definición exacta en el código (qué costo, qué ventana, qué umbral) que
el modelo no ve. Sin ella improvisa y dos respuestas a la misma pregunta usan
definiciones distintas. Aquí se recuperan las 2-3 métricas que la pregunta
nombra y se le dan al modelo con su fórmula, herramienta y advertencias.

Fuente: knowledge/metricas.yaml (cada entrada cita el archivo:línea del código).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from motoshop_api.llm.knowledge_base import load_yaml
from motoshop_api.llm.lexical import BM25Index, tokens

# Una métrica entra solo si la pregunta comparte con ella términos
# distintivos: por encima de este puntaje BM25 y de este % del mejor.
_MIN_SCORE = 2.2
_MIN_RATIO = 0.55


@dataclass
class _Cache:
    key: int = 0
    index: BM25Index | None = None
    entries: dict[str, dict[str, Any]] | None = None


_cache = _Cache()


def _metrics() -> tuple[BM25Index, dict[str, dict[str, Any]]]:
    data = load_yaml("metricas.yaml")
    key = id(data)
    if _cache.key != key or _cache.index is None:
        entries = {
            str(item["id"]): item
            for item in (data.get("metricas") or [])
            if isinstance(item, dict) and item.get("id")
        }

        def text(item: dict[str, Any]) -> str:
            alias = " ".join(str(a) for a in item.get("alias") or [])
            # Nombre y alias pesan más que la definición: son como lo pide el dueño.
            return f"{item.get('nombre', '')} {item.get('nombre', '')} {alias} {alias} {item.get('definicion', '')}"

        _cache.index = BM25Index.build((item_id, text(item)) for item_id, item in entries.items())
        _cache.entries = entries
        _cache.key = key
    return _cache.index, _cache.entries or {}


def relevant_metrics(question: str, tenant_id: str, limit: int = 3) -> list[dict[str, Any]]:
    index, entries = _metrics()
    if not len(index) or not tokens(question):
        return []
    ranked = index.search(question, limit=limit * 3)
    if not ranked:
        return []
    best = ranked[0][1]
    selected = []
    for item_id, score in ranked:
        if score < _MIN_SCORE or score < best * _MIN_RATIO:
            continue
        entry = entries[item_id]
        negocios = entry.get("negocios") or []
        if negocios and tenant_id not in negocios:
            continue
        selected.append({**entry, "_score": round(score, 2)})
        if len(selected) >= limit:
            break
    return selected


def format_metrics(metrics: list[dict[str, Any]]) -> str:
    if not metrics:
        return ""
    lines = [
        "Definiciones oficiales de las métricas que nombra la pregunta "
        "(úsalas tal cual; no cambies la fórmula ni el umbral):"
    ]
    for item in metrics:
        tools = ", ".join(item.get("herramientas") or [])
        line = f"- {item.get('nombre')}: {item.get('definicion', '').strip()}"
        if item.get("formula"):
            line += f" Fórmula: {str(item['formula']).strip()}."
        if tools:
            line += f" La calcula: {tools}."
        lines.append(line)
        for warning in (item.get("advertencias") or [])[:2]:
            lines.append(f"  Advertencia: {str(warning).strip()}")
    return "\n".join(lines)

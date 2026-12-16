"""Ejemplos pregunta -> herramienta recuperados por parecido (few-shot).

Las reglas del prompt dicen QUÉ herramienta usar en abstracto; un ejemplo
parecido lo muestra. Se recuperan pocos (3) y solo de herramientas que el
negocio tiene habilitadas, para no sugerir algo que el modelo no puede usar.

Fuente: knowledge/ejemplos.yaml.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from motoshop_api.llm.knowledge_base import load_yaml
from motoshop_api.llm.lexical import BM25Index

_MIN_SCORE = 1.5

_state: dict[str, Any] = {"key": None, "index": None, "entries": {}}


def all_examples() -> dict[str, dict[str, Any]]:
    data = load_yaml("ejemplos.yaml")
    key = id(data)
    if _state["key"] != key:
        entries = {
            str(item["id"]): item
            for item in (data.get("ejemplos") or [])
            if isinstance(item, dict) and item.get("id") and item.get("q") and item.get("tool")
        }
        _state["entries"] = entries
        _state["index"] = BM25Index.build((k, str(v["q"])) for k, v in entries.items())
        _state["key"] = key
    return _state["entries"]


def similar_examples(
    question: str,
    tenant_id: str,
    enabled_tools: Iterable[str],
    *,
    limit: int = 3,
    exclude_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    entries = all_examples()
    index: BM25Index = _state["index"]
    if not entries or index is None:
        return []
    enabled = set(enabled_tools)
    excluded = set(exclude_ids)
    out = []
    for item_id, score in index.search(question, limit=limit * 6):
        if score < _MIN_SCORE or item_id in excluded:
            continue
        item = entries[item_id]
        if item["tool"] not in enabled:
            continue
        if item.get("negocio") and item["negocio"] != tenant_id:
            continue
        out.append({**item, "_score": round(score, 2)})
        if len(out) >= limit:
            break
    return out


def examples_by_tool(exclude_ids: Iterable[str] = ()) -> dict[str, list[str]]:
    excluded = set(exclude_ids)
    grouped: dict[str, list[str]] = {}
    for item_id, item in all_examples().items():
        if item_id not in excluded:
            grouped.setdefault(item["tool"], []).append(str(item["q"]))
    return grouped


def format_examples(examples: list[dict[str, Any]]) -> str:
    if not examples:
        return ""
    lines = [
        "Preguntas parecidas ya resueltas y la herramienta que sirvió "
        "(guía, no obligación; los argumentos dependen de la pregunta actual):"
    ]
    for item in examples:
        args = item.get("args")
        call = item["tool"] + (f" {args}" if args else "")
        line = f"- «{item['q']}» -> {call}"
        if item.get("nota"):
            line += f" ({item['nota']})"
        lines.append(line)
    return "\n".join(lines)

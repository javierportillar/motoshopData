"""Chequeo de cifras: ¿cada número de la respuesta salió de una tool del turno?

Por ahora solo mide (`cifras_sin_respaldo` en la traza): no cambia ni bloquea
la respuesta. Una cifra cuenta como respaldada si coincide, con tolerancia de
redondeo, con algún número de los resultados de tools o del mensaje del
usuario. Los números derivados (sumas, variaciones que calcula el modelo)
salen como "sin respaldo": eso es justo lo que se quiere ver.

Se ignoran los números chicos sin unidad (conteos, numeración, días), los
años y las partes de fechas, porque generan ruido y casi nunca son la cifra
que el usuario usa para decidir.
"""

from __future__ import annotations

import json
import re
from typing import Any

_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{4}-\d{2}\b"
)
_NUMBER_RE = re.compile(
    r"(?P<money>\$\s?)?"
    r"(?P<num>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?P<suffix>\s?(?:%|millones|millón|millon|mil\b|M\b|k\b))?",
    re.IGNORECASE,
)
_LIST_MARKER_RE = re.compile(r"^\s*\d+[.)]\s", re.MULTILINE)
_RELATIVE_TOLERANCE = 0.005
_MULTIPLIERS = {"millones": 1e6, "millón": 1e6, "millon": 1e6, "m": 1e6, "mil": 1e3, "k": 1e3}


def _interpretations(raw: str) -> set[float]:
    """Valores posibles de un número escrito en es-CO o en en-US."""
    values: set[float] = set()
    candidates = {raw}
    if "." in raw and "," in raw:
        if raw.rfind(",") > raw.rfind("."):
            candidates = {raw.replace(".", "").replace(",", ".")}
        else:
            candidates = {raw.replace(",", "")}
    elif "." in raw or "," in raw:
        sep = "." if "." in raw else ","
        groups = raw.split(sep)
        thousands = len(groups) > 1 and all(len(group) == 3 for group in groups[1:])
        if thousands:
            candidates.add(raw.replace(sep, ""))
        if len(groups) == 2:
            candidates.add(raw.replace(sep, "."))
    for candidate in candidates:
        try:
            values.add(float(candidate))
        except ValueError:
            continue
    return values


def extract_figures(text: str) -> list[dict[str, Any]]:
    """Cifras relevantes del texto: dinero, porcentajes, decimales o ≥ 100."""
    cleaned = _DATE_RE.sub(" ", text)
    cleaned = _LIST_MARKER_RE.sub(" ", cleaned)
    figures = []
    for match in _NUMBER_RE.finditer(cleaned):
        raw = match.group("num")
        suffix = (match.group("suffix") or "").strip().lower()
        money = bool(match.group("money"))
        values = _interpretations(raw)
        if not values:
            continue
        multiplier = _MULTIPLIERS.get(suffix, 1.0)
        values = {value * multiplier for value in values}
        has_decimals = bool(re.search(r"[.,]\d{1,2}$", raw)) and not re.search(r"[.,]\d{3}$", raw)
        biggest = max(values)
        is_year = not money and not suffix and raw.isdigit() and 1900 <= int(raw) <= 2100
        if is_year:
            continue
        if not (money or suffix == "%" or has_decimals or biggest >= 100 or multiplier > 1):
            continue
        figures.append({
            "texto": match.group(0).strip(), "valores": values, "porcentaje": suffix == "%",
        })
    return figures


def _numbers_in(value: Any, out: set[float]) -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, int | float):
        out.add(float(value))
        return
    if isinstance(value, str):
        for match in _NUMBER_RE.finditer(_DATE_RE.sub(" ", value)):
            out.update(_interpretations(match.group("num")))
        return
    if isinstance(value, dict):
        for item in value.values():
            _numbers_in(item, out)
    elif isinstance(value, list | tuple):
        for item in value:
            _numbers_in(item, out)


def evidence_numbers(tool_results: list[Any], user_message: str = "") -> set[float]:
    numbers: set[float] = set()
    for result in tool_results:
        _numbers_in(result, numbers)
    _numbers_in(user_message, numbers)
    # Porcentajes guardados como fracción (0,384) y como porcentaje (38,4).
    numbers |= {value * 100 for value in numbers if 0 < abs(value) <= 1}
    return numbers


def _close(value: float, evidence: float) -> bool:
    if value == evidence:
        return True
    scale = max(abs(value), abs(evidence))
    return abs(value - evidence) <= max(scale * _RELATIVE_TOLERANCE, 0.51)


def check_figures(answer: str, tool_results: list[Any], user_message: str = "") -> dict[str, Any]:
    figures = extract_figures(answer)
    if not figures:
        return {"cifras": 0, "cifras_sin_respaldo": 0, "ejemplos": []}
    evidence = sorted(evidence_numbers(tool_results, user_message))
    unsupported = []
    for figure in figures:
        backed = any(
            _close(value, number) for value in figure["valores"] for number in evidence
        )
        if not backed:
            unsupported.append(figure["texto"])
    return {
        "cifras": len(figures),
        "cifras_sin_respaldo": len(unsupported),
        "ejemplos": unsupported[:10],
    }


def tool_payloads_for_grounding(messages: list[dict]) -> list[Any]:
    """Resultados de tools tal como los vio el modelo en este turno."""
    payloads = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            payloads.append(json.loads(message.get("content") or "null"))
        except (TypeError, ValueError):
            payloads.append(message.get("content"))
    return payloads

"""Chequeo de cifras: ¿cada número de la respuesta salió de una tool del turno?

Por ahora solo mide (`cifras_sin_respaldo` en la traza): no cambia ni bloquea
la respuesta. Una cifra cuenta como respaldada si coincide, con tolerancia de
redondeo, con algún número de los resultados de tools o del mensaje del
usuario. Los números derivados (sumas, variaciones que calcula el modelo)
salen como "sin respaldo": eso es justo lo que se quiere ver.

Se ignoran los números chicos sin unidad (conteos, numeración, días), los
años y las partes de fechas, porque generan ruido y casi nunca son la cifra
que el usuario usa para decidir.

Asistente v4: `cifras_sin_respaldo_tras_calculo` además acepta, como cifras
explicables, los redondeos según la precisión mostrada («$5,5 millones»), las
cifras de la respuesta anterior de la conversación y las cuentas entre dos
números de la respuesta o de los datos (cociente, participación, variación,
diferencia y suma). Lo que queda ahí es lo que el verificador manda a revisar.
El campo `cifras_sin_respaldo` conserva su sentido original.
"""

from __future__ import annotations

import bisect
import json
import re
from collections.abc import Iterable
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
        fraction = re.split(r"[.,]", raw)[-1] if re.search(r"[.,]", raw) else ""
        tolerances: dict[float, float] = {}
        for value in values:
            # Media unidad del último dígito mostrado en cada lectura: «47,3 %»
            # ±0,05; «$5,5 millones» ±50.000; «77.777» leído como decimal ±0,0005.
            decimals = 0 if (value / multiplier).is_integer() else len(fraction)
            if money and decimals >= 3:
                continue  # «$77.777» son pesos, no 77,777
            tolerances[value] = 0.5 * 10 ** -decimals * multiplier
        figures.append({
            "texto": match.group(0).strip(), "valores": values, "porcentaje": suffix == "%",
            "tolerancias": tolerances,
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


_MAX_OPERANDS = 400
_DERIVATION_ROUNDS = 2


def _near(sorted_values: list[float], target: float, tolerance: float) -> bool:
    index = bisect.bisect_left(sorted_values, target - tolerance)
    return index < len(sorted_values) and sorted_values[index] <= target + tolerance


def _grounded_in(sorted_values: list[float], value: float) -> bool:
    """Misma tolerancia que _close, con búsqueda binaria."""
    return _near(sorted_values, value, max(abs(value) * _RELATIVE_TOLERANCE, 0.51))


def _data_operands(tool_results: list[Any]) -> set[float]:
    """Números de los datos; si son demasiados, solo los de primer y segundo nivel."""
    data: set[float] = set()
    for result in tool_results:
        _numbers_in(result, data)
    if len(data) <= _MAX_OPERANDS:
        return data
    data = set()
    for result in tool_results:
        if not isinstance(result, dict):
            continue
        for value in result.values():
            nested = value.values() if isinstance(value, dict) else [value]
            for item in nested:
                if isinstance(item, int | float) and not isinstance(item, bool):
                    data.add(float(item))
    return data


def _derivable(value: float, tolerance: float, operands: list[float]) -> bool:
    """¿Sale `value` de una cuenta entre dos operandos respaldados? Cociente,
    participación, variación %, diferencia o suma; nunca con ella misma."""
    v = abs(value)
    tol = max(tolerance, v * 0.0015)
    pool = [x for x in operands if abs(x - v) > tol]
    for b in pool:
        if b <= 0:
            continue
        ratio_tol = tol * b
        candidates = (
            (v * b, ratio_tol),                    # a / b = v (ticket promedio)
            (v / 100 * b, ratio_tol / 100),        # a / b × 100 = v (participación)
            (b * (1 + v / 100), ratio_tol / 100),  # variación positiva
            (b * (1 - v / 100), ratio_tol / 100),  # variación negativa
            (b + v, tol),                          # a - b = v
            (b - v, tol),                          # b - a = v
            (v - b, tol),                          # a + b = v
        )
        for target, target_tol in candidates:
            if target > 0 and _near(pool, target, target_tol):
                return True
    return False


def _previous_numbers(texts: list[str]) -> set[float]:
    numbers: set[float] = set()
    for text in texts:
        _numbers_in(text, numbers)
    return numbers


def check_figures_v4(
    answer: str,
    tool_results: list[Any],
    user_message: str = "",
    previous_answers: Iterable[str] = (),
) -> dict[str, Any]:
    """Como check_figures, más las cifras explicables por redondeo, por la
    respuesta anterior o por una cuenta entre números respaldados.

    Solo son operandos los números respaldados (datos, mensaje del usuario,
    respuesta anterior y cifras de la respuesta que salen de esos datos): tres
    números inventados y coherentes entre sí no se respaldan unos a otros.
    """
    base = check_figures(answer, tool_results, user_message)
    empty = {"cifras_derivadas": 0, "cifras_sin_respaldo_tras_calculo": 0,
             "ejemplos_tras_calculo": []}
    if not base["cifras_sin_respaldo"]:
        return {**base, **empty}
    previous = [text for text in previous_answers if isinstance(text, str)]
    direct = sorted(evidence_numbers(tool_results, user_message))
    extended = sorted(set(direct) | _previous_numbers(previous))
    grounded: set[float] = _data_operands(tool_results) | _previous_numbers(previous)
    _numbers_in(user_message, grounded)
    answer_numbers: set[float] = set()
    _numbers_in(answer, answer_numbers)
    grounded |= {x for x in answer_numbers if _grounded_in(direct, x)}

    pending = []
    for figure in extract_figures(answer):
        values = figure["valores"]
        if any(_grounded_in(direct, value) for value in values):
            continue  # respaldo directo: no cuenta en ninguna de las dos medidas nuevas
        pending.append(figure)
    derived = 0
    for _ in range(_DERIVATION_ROUNDS):
        operands = sorted(x for x in grounded if x != 0)
        still = []
        for figure in pending:
            explaining = next(
                (
                    value for value, tolerance in figure["tolerancias"].items()
                    if _grounded_in(extended, value)
                    or _near(extended, value, tolerance + 1e-9)
                    or _derivable(value, tolerance, operands)
                ),
                None,
            )
            if explaining is not None:
                derived += 1
                grounded.add(explaining)
            else:
                still.append(figure)
        if len(still) == len(pending):
            break
        pending = still
    unexplained = [figure["texto"] for figure in pending]
    return {
        **base,
        "cifras_derivadas": derived,
        "cifras_sin_respaldo_tras_calculo": len(unexplained),
        "ejemplos_tras_calculo": unexplained[:10],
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

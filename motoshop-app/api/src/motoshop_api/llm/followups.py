"""Preguntas de seguimiento: "¿y de ATMOPEL?", "¿y el mes pasado?", "ese producto".

Sola, "¿y de ATMOPEL?" no dice qué se pide: la recuperación (herramientas,
ejemplos, definiciones) la trataría como una pregunta sobre un proveedor
cualquiera. Se reescribe a una consulta autónoma sumando la pregunta
anterior del usuario y, si hay deícticos ("ese", "esos"), las entidades que
la respuesta anterior mencionó. Es determinista (sin llamada extra al
modelo) y solo alimenta la recuperación y una nota en el prompt: la pregunta
que se guarda y se responde sigue siendo la del usuario.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_START = re.compile(
    r"^\s*[¿¡]?\s*(?:y|e|tambi[eé]n|ahora|igual|lo mismo|qu[eé] tal|ok,? y|listo,? y|"
    r"vale,? y|bueno,? y|pero|solo|s[oó]lo|mejor|en vez|ord[eé]n\w*|filtr\w*|quita\w*)\b",
    re.IGNORECASE,
)
# "este mes", "esta mañana", "esta semana" son tiempo, no referencia a la respuesta.
_TIME_DEICTIC = re.compile(
    r"\b(?:est[ea]|es[ea])\s+(?:mes|a[nñ]o|semana|d[ií]a|ma[nñ]ana|tarde|noche|"
    r"trimestre|semestre|per[ií]odo|periodo|quincena|lunes|martes|mi[eé]rcoles|jueves|"
    r"viernes|s[aá]bado|domingo)\b",
    re.IGNORECASE,
)
# Una pregunta con su propio código (3+ dígitos) ya dice de qué habla.
_OWN_CODE = re.compile(r"\b\d{3,}\b")
WEAK_MAX_WORDS = 6
_DEICTIC = re.compile(
    r"\b(?:es[eao]s?|est[eao]s?|aquel(?:l[oa]s?)?|el mismo|la misma|los mismos|las mismas|"
    r"lo anterior|lo mismo|de ah[ií]|anterior(?:es)?|ell[oa]s|dich[oa]s?)\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"\w+", re.UNICODE)
MAX_WORDS = 12


@dataclass
class FollowUp:
    is_followup: bool
    standalone: str
    previous: str = ""
    entities: tuple[str, ...] = ()
    # "fuerte": empieza con "y...", "solo..." o señala ("ese", "esos").
    # "debil": solo es corta; puede ser una pregunta nueva.
    strength: str = ""

    def trace(self) -> dict[str, Any]:
        if not self.is_followup:
            return {"seguimiento": False}
        return {"seguimiento": self.strength, "anterior": self.previous[:160],
                "entidades": list(self.entities)[:5]}


def _previous_turn(history: list[dict]) -> tuple[str, dict | None]:
    previous_user, previous_assistant = "", None
    for row in reversed(history or []):
        if not isinstance(row, dict):
            continue
        role = row.get("role")
        if role == "assistant" and previous_assistant is None and not previous_user:
            previous_assistant = row
        elif role == "user":
            previous_user = str(row.get("content") or "")
            break
    return previous_user, previous_assistant


def _entity_labels(row: dict | None) -> tuple[str, ...]:
    labels: list[str] = []
    for ref in (row or {}).get("entity_refs") or []:
        if isinstance(ref, dict):
            label = ref.get("label") or ref.get("entity_id")
            if label and str(label) not in labels:
                labels.append(str(label))
    return tuple(labels[:5])


def rewrite_followup(question: str, history: list[dict]) -> FollowUp:
    previous, assistant_row = _previous_turn(history)
    words = _WORD.findall(question or "")
    if not previous or not words or len(words) > MAX_WORDS:
        return FollowUp(False, question)
    starts = bool(_START.match(question))
    deictic = bool(_DEICTIC.search(_TIME_DEICTIC.sub(" ", question))) and not _OWN_CODE.search(question)
    if starts or deictic:
        strength = "fuerte"
    elif len(words) <= WEAK_MAX_WORDS:
        strength = "debil"
    else:
        return FollowUp(False, question)
    entities = _entity_labels(assistant_row) if deictic else ()
    parts = [previous.strip(), question.strip(), *entities]
    return FollowUp(True, " ".join(p for p in parts if p), previous.strip(), entities, strength)


def format_followup(followup: FollowUp) -> str:
    if not followup.is_followup:
        return ""
    if followup.strength == "debil":
        return (
            "Si la pregunta actual no se entiende sola, interprétala como continuación de la "
            f"anterior del usuario: «{followup.previous[:300]}»."
        )
    text = (
        f"La pregunta actual continúa la anterior del usuario: «{followup.previous[:300]}». "
        "Resuélvela con el mismo enfoque y las mismas herramientas, cambiando solo lo que "
        "el usuario cambió (proveedor, producto, período o formato)."
    )
    if followup.entities:
        text += " Entidades mencionadas en la respuesta anterior: " + ", ".join(followup.entities) + "."
    return text

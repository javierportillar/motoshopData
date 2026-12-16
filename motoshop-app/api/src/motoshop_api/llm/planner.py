"""Plan para preguntas compuestas, de "por qué" y de recomendación.

Una pregunta como "¿por qué bajaron las ventas?" no se responde con una
herramienta: hay que cuantificar el cambio, ubicar dónde está y descartar
causas de datos o de stock antes de concluir. Sin plan, el modelo llama una
herramienta y especula. El plan es determinista (plantillas por tipo, sin
llamada extra al modelo): agrega pasos al prompt, asegura que las
herramientas de cada paso se ofrezcan y marca la pregunta como "análisis"
para el enrutamiento de modelo.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_CAUSAL = re.compile(
    r"\b(?:por\s*qu[eé]|a\s+qu[eé]\s+se\s+debe|qu[eé]\s+pas[oó]|qu[eé]\s+explica|"
    r"cu[aá]l\s+(?:es|fue)\s+la\s+causa|causas?\s+de|raz[oó]n\s+de)\b",
    re.IGNORECASE,
)
_RECOMMEND = re.compile(
    r"\b(?:recomi[eé]nd\w*|recomendaci\w*|estrategia|qu[eé]\s+(?:hago|har[ií]as|me\s+aconsejas)|"
    r"plan\s+de\s+acci[oó]n|c[oó]mo\s+mejor\w*|qu[eé]\s+deber[ií]a\s+hacer)\b",
    re.IGNORECASE,
)
# Tras "?" o "." solo empieza otra pregunta si arranca como pregunta; si no,
# es una aclaración de la misma ("¿de qué estamos sobrados? o sea...").
_NEW_QUESTION = (
    r"(?=[¿¡]?\s*(?:y\s+|tambi[eé]n\s+|adem[aá]s\s+)?(?:qu[eé]|cu[aá]nt[oa]s?|cu[aá]l(?:es)?|"
    r"c[oó]mo|qui[eé]n(?:es)?|cu[aá]ndo|d[oó]nde|hay\s+alg[uú]n|dame|p[aá]same|mu[eé]strame)\b)"
)
_SPLIT = re.compile(
    r"\s*(?:\?\s*" + _NEW_QUESTION + r"|;|\.\s+" + _NEW_QUESTION + r"|\by\s+adem[aá]s\b|\badem[aá]s\b|"
    r"\by\s+tambi[eé]n\b|\by\s+luego\b|\by\s+despu[eé]s\b|\by\s+(?=(?:dec[ií]me|dime|"
    r"mu[eé]strame|p[aá]same|cu[aá]nto|cu[aá]ndo|cu[aá]les?|qu[eé]|c[oó]mo|qui[eé]n|lo\s+que|"
    r"ya\s+se|si\s+))|,\s*y\s+)\s*",
    re.IGNORECASE,
)
MIN_PART_WORDS = 3
_PURCHASES = re.compile(r"\bcompr(?:a|as|amos|é|e)\b|proveedor", re.IGNORECASE)
_CUSTOMERS = re.compile(r"\bclientes?\b", re.IGNORECASE)
_STOCK = re.compile(r"\b(?:stock|inventario|agot\w+|existencias?)\b", re.IGNORECASE)


@dataclass
class Plan:
    kind: str = "simple"           # simple | compuesta | causal | recomendacion
    steps: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    @property
    def is_analysis(self) -> bool:
        return self.kind != "simple"

    def trace(self) -> dict[str, Any]:
        if self.kind == "simple":
            return {"tipo": "simple"}
        return {"tipo": self.kind, "pasos": len(self.steps), "tools": self.tools}


def _causal_plan(question: str) -> Plan:
    if _PURCHASES.search(question):
        tools = ["get_compras_periodo", "analizar_compras_periodo", "get_proveedores_resumen",
                 "compare_periods", "get_estado_pipeline"]
        where = "proveedores y documentos de compra que explican la diferencia"
    elif _CUSTOMERS.search(question):
        tools = ["get_top_clientes", "get_clientes_recurrentes", "get_cohortes_clientes",
                 "compare_periods", "get_estado_pipeline"]
        where = "clientes que dejaron de comprar o compraron menos"
    else:
        tools = ["compare_periods", "get_kpis_month", "get_analisis_modulo",
                 "get_top_productos_periodo", "get_estado_pipeline", "get_inventario_overview"]
        where = "productos, proveedores y horas que más explican la diferencia"
    steps = [
        "Cuantifica el cambio: período actual frente al comparable anterior, con cifras.",
        f"Ubica dónde está el cambio: {where}.",
        "Descarta causas de datos y de stock antes de culpar a la demanda: corte de datos "
        "y corridas del pipeline, productos agotados que sí se pedían.",
        "Concluye solo con lo que mostraron las herramientas; separa hechos de hipótesis "
        "y di qué no se puede saber con estos datos.",
    ]
    if _STOCK.search(question) and "get_inventario_overview" not in tools:
        tools.append("get_inventario_overview")
    return Plan("causal", steps, tools)


def _recommendation_plan(question: str) -> Plan:
    tools = ["get_inventario_overview", "get_analisis_modulo", "get_productos_para_reponer"]
    if _PURCHASES.search(question):
        tools.append("get_proveedores_resumen")
    steps = [
        "Diagnostica primero con datos (inventario, ventas, márgenes según lo que se pide).",
        "Da recomendaciones concretas y priorizadas, cada una con la cifra que la respalda.",
        "Menciona el riesgo o supuesto principal de cada recomendación.",
    ]
    return Plan("recomendacion", steps, tools)


def split_parts(text: str, rank_tool: Callable[[str], str | None]) -> list[str]:
    """Partes que piden cosas distintas: cada una lleva a otra herramienta.

    "¿De qué estamos sobrados? hay mercancía de más..." tiene dos oraciones
    pero una sola necesidad: las dos llevan a la misma herramienta y se
    funden. Una parte sin herramienta clara se funde con la anterior.
    """
    pieces = [p.strip(" ¿?.,") for p in _SPLIT.split(text) if p and p.strip(" ¿?.,")]
    merged: list[tuple[str, str | None]] = []
    for piece in pieces:
        tool = rank_tool(piece) if len(piece.split()) >= MIN_PART_WORDS else None
        if merged and (tool is None or tool == merged[-1][1]):
            merged[-1] = (f"{merged[-1][0]} {piece}", merged[-1][1])
        elif merged and merged[-1][1] is None:
            merged[-1] = (f"{merged[-1][0]} {piece}", tool)
        else:
            merged.append((piece, tool))
    distinct = [part for part, tool in merged if tool]
    return distinct if len({tool for _, tool in merged if tool}) >= 2 else []


def plan_question(question: str, rank_tool: Callable[[str], str | None] | None = None) -> Plan:
    text = str(question or "").strip()
    if not text:
        return Plan()
    if _CAUSAL.search(text):
        plan = _causal_plan(text)
    elif _RECOMMEND.search(text):
        plan = _recommendation_plan(text)
    else:
        plan = Plan()
    parts = split_parts(text, rank_tool) if rank_tool else []
    if len(parts) >= 2:
        plan.parts = parts
        if plan.kind == "simple":
            plan.kind = "compuesta"
            plan.steps = [f"Responde por separado: «{part}»." for part in parts] + [
                "Al final, une las respuestas si se relacionan; no mezcles cifras de una parte en otra."
            ]
    return plan


def format_plan(plan: Plan) -> str:
    if plan.kind == "simple" or not plan.steps:
        return ""
    title = {
        "causal": "Pregunta de causa: sigue este plan antes de concluir",
        "recomendacion": "Pregunta de recomendación: sigue este plan",
        "compuesta": "La pregunta tiene varias partes",
    }[plan.kind]
    lines = [f"{title}:"] + [f"{i}. {step}" for i, step in enumerate(plan.steps, 1)]
    if plan.tools:
        lines.append("Herramientas útiles para el plan: " + ", ".join(plan.tools) + ".")
    return "\n".join(lines)

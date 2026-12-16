"""Arma el contexto v3 de una pregunta que va al modelo.

Une, según los interruptores encendidos, las piezas de recuperación:
seguimiento -> consulta autónoma -> definiciones, ejemplos, plan ->
herramientas a ofrecer -> modelo. El chat y la evaluación offline usan esta
misma función, así lo que se mide es lo que corre en producción.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from motoshop_api.llm.examples_bank import format_examples, similar_examples
from motoshop_api.llm.followups import FollowUp, format_followup, rewrite_followup
from motoshop_api.llm.planner import Plan, format_plan, plan_question
from motoshop_api.llm.semantic_layer import format_metrics, relevant_metrics
from motoshop_api.llm.tool_selector import select_tools

_WORDS = re.compile(r"\w+", re.UNICODE)


@dataclass
class V3Context:
    features: frozenset[str]
    tools: list[dict]
    prompt_extra: str = ""
    model: str | None = None
    trace: dict[str, Any] = field(default_factory=dict)


def analysis_model() -> str | None:
    value = os.environ.get("ASSISTANT_ANALYSIS_MODEL", "").strip()
    if not value:
        from motoshop_api.config import settings

        value = str(getattr(settings, "assistant_analysis_model", "") or "").strip()
    return value or None


def _previous_tools(history: list[dict]) -> list[str]:
    for row in reversed(history or []):
        if isinstance(row, dict) and row.get("role") == "assistant":
            tools = row.get("tools_used") or []
            return [str(t) for t in tools if isinstance(t, str)] if isinstance(tools, list) else []
    return []


def build_v3_context(
    question: str,
    history: list[dict],
    tool_defs: Sequence[dict],
    *,
    tenant_id: str,
    features: Iterable[str],
    exclude_example_ids: Iterable[str] = (),
) -> V3Context:
    active = frozenset(features)
    context = V3Context(active, list(tool_defs))
    if not active:
        return context
    excluded = tuple(exclude_example_ids)
    enabled = [d["function"]["name"] for d in tool_defs]
    sections: list[str] = []

    followup = (
        rewrite_followup(question, history) if "seguimientos" in active
        else FollowUp(False, question)
    )
    query = followup.standalone
    if followup.is_followup:
        sections.append(format_followup(followup))
        context.trace["seguimiento"] = followup.trace()

    def rank_tool(part: str) -> str | None:
        selection = select_tools(part, tool_defs, tenant_id=tenant_id, k=3,
                                 exclude_example_ids=excluded)
        if selection.mode != "subset" or selection.top_score < 2.0 or not selection.ranked:
            return None
        return selection.ranked[0]

    plan = (
        plan_question(question, rank_tool) if active & {"planificador", "modelo_analisis"}
        else Plan()
    )

    if "definiciones" in active:
        metrics = relevant_metrics(query, tenant_id)
        if metrics:
            sections.append(format_metrics(metrics))
        context.trace["definiciones"] = [m["id"] for m in metrics]

    if "ejemplos" in active:
        examples = similar_examples(query, tenant_id, enabled, limit=3, exclude_ids=excluded)
        if examples:
            sections.append(format_examples(examples))
        context.trace["ejemplos"] = [e["id"] for e in examples]

    plan_tools: list[str] = []
    if "planificador" in active and plan.kind != "simple":
        sections.append(format_plan(plan))
        plan_tools = list(plan.tools)
        context.trace["plan"] = plan.trace()

    if "seleccion_tools" in active:
        for part in plan.parts if "planificador" in active else []:
            part_selection = select_tools(
                part, tool_defs, tenant_id=tenant_id, k=3, exclude_example_ids=excluded
            )
            if part_selection.mode == "subset":
                plan_tools.extend(part_selection.ranked[:3])
        short = len(_WORDS.findall(question or "")) <= 6
        history_tools = _previous_tools(history) if (followup.is_followup or short) else []
        if followup.strength == "debil":
            # Puede ser una pregunta nueva y corta: también se ofrece lo que pide sola.
            alone = select_tools(question, tool_defs, tenant_id=tenant_id, k=4,
                                 exclude_example_ids=excluded)
            if alone.mode == "subset":
                plan_tools.extend(alone.ranked[:4])
        selection = select_tools(
            query,
            tool_defs,
            tenant_id=tenant_id,
            history_tools=history_tools,
            plan_tools=plan_tools,
            exclude_example_ids=excluded,
            families="familias_tools" in active,
        )
        context.tools = selection.tools
        context.trace["seleccion"] = selection.trace()

    if "modelo_analisis" in active and plan.is_analysis:
        context.model = analysis_model()
        context.trace["modelo_ruta"] = "analisis" if context.model else "analisis_sin_modelo"

    sections = [s for s in sections if s]
    if sections:
        context.prompt_extra = "Guía para esta pregunta:\n\n" + "\n\n".join(sections)
    return context

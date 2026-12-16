"""Métricas offline del asistente v3 frente a v2 (sin modelo, sin datos reales).

Mide la parte determinista de v3, que es la que se puede medir sin gastar
modelo: qué herramientas se ofrecen, cuántos tokens cuesta cada llamada, si
el plan y la reescritura de seguimientos se disparan cuando deben, si las
definiciones y documentos recuperados son los correctos y si el validador
SQL rechaza lo que debe. Lo que solo se ve con el modelo (si elige bien,
si responde bien) se mide en los nodos con run_live.py --features.

Conjuntos:
- golden_v0.yaml: preguntas reales de producción (router + live).
- holdout_v3.yaml: set CIEGO, escrito por un agente que no vio el selector,
  los ejemplos ni golden. Es el número honesto.
- v3_cases.yaml: casos etiquetados de definiciones, conocimiento y SQL.

Control de fuga: para cada pregunta evaluada se excluyen los ejemplos de
knowledge/ejemplos.yaml que se le parecen (Jaccard de términos >= 0,6).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from motoshop_api.llm.examples_bank import all_examples
from motoshop_api.llm.features import SAFE_FEATURES
from motoshop_api.llm.followups import rewrite_followup
from motoshop_api.llm.lexical import tokens
from motoshop_api.llm.planner import plan_question
from motoshop_api.llm.qa_chat import build_qa_system
from motoshop_api.llm.semantic_layer import relevant_metrics
from motoshop_api.llm.v3_context import build_v3_context

EVALS_DIR = Path(__file__).resolve().parent
CUTOFF = "2026-12-15"
LEAK_JACCARD = 0.6
CHARS_PER_TOKEN = 3.6


def _load(name: str) -> dict[str, Any]:
    path = EVALS_DIR / name
    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}


def _jaccard(a: str, b: str) -> float:
    left, right = set(tokens(a)), set(tokens(b))
    return len(left & right) / max(1, len(left | right))


def leaked_examples(question: str) -> list[str]:
    return [i for i, e in all_examples().items() if _jaccard(question, e["q"]) >= LEAK_JACCARD]


def selection_cases() -> dict[str, list[dict[str, Any]]]:
    golden = _load("golden_v0.yaml")
    real: list[dict[str, Any]] = []
    for case in golden.get("router", []) + golden.get("router_holdout", []):
        expect = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
        expect = [e for e in expect if e != "llm"]
        if expect:
            real.append({"id": case["id"], "tenant": case["tenant"], "q": case["q"],
                         "acceptable": expect, "tipo": "simple"})
    for case in golden.get("live", []):
        real.append({"id": case["id"], "tenant": case["tenant"], "q": case["q"],
                     "acceptable": case["expect_tools"], "tipo": "simple"})
    blind = [
        {**case, "required": case.get("required") or []}
        for case in _load("holdout_v3.yaml").get("casos", [])
    ]
    return {"golden": real, "ciego": blind}


def _history_for(case: dict[str, Any]) -> list[dict]:
    if not case.get("previa"):
        return []
    return [
        {"role": "user", "content": case["previa"]},
        {"role": "assistant", "content": "(respuesta anterior)", "tools_used": []},
    ]


def _tokens_for(tenant: str, tool_defs: list[dict], context) -> tuple[int, int]:
    full_prompt = build_qa_system(tenant, latest_date=CUTOFF, purchase_cutoff=CUTOFF,
                                  sales_cutoff=CUTOFF)
    v2 = len(full_prompt) + len(json.dumps(tool_defs, ensure_ascii=False))
    offered = {d["function"]["name"] for d in context.tools}
    prompt = build_qa_system(tenant, latest_date=CUTOFF, purchase_cutoff=CUTOFF,
                             sales_cutoff=CUTOFF, available_tools=offered)
    if context.prompt_extra:
        prompt = f"{prompt}\n\n{context.prompt_extra}"
    v3 = len(prompt) + len(json.dumps(context.tools, ensure_ascii=False))
    return round(v2 / CHARS_PER_TOKEN), round(v3 / CHARS_PER_TOKEN)


def selection_eval(cases: list[dict[str, Any]], tool_defs_of, *, features,
                   ablate_examples: bool = False) -> dict[str, Any]:
    rows = []
    all_ids = list(all_examples())
    for case in cases:
        defs = tool_defs_of(case["tenant"])
        exclude = all_ids if ablate_examples else leaked_examples(case["q"])
        context = build_v3_context(
            case["q"], _history_for(case), defs, tenant_id=case["tenant"],
            features=features, exclude_example_ids=exclude,
        )
        offered = [d["function"]["name"] for d in context.tools]
        selection = context.trace.get("seleccion", {})
        ranked_top = None
        if selection.get("modo") == "subset":
            # Primera tool del ranking fusionado (ignora base y compañeras).
            ranked_top = next(
                (n for n in _ranked(case, defs, exclude, features) if n in offered), None
            )
        required = case.get("required") or []
        v2_tokens, v3_tokens = _tokens_for(case["tenant"], defs, context)
        rows.append({
            "id": case["id"],
            "tenant": case["tenant"],
            "tipo": case.get("tipo", "simple"),
            "hit": any(t in offered for t in case["acceptable"]),
            "requeridas_ok": all(t in offered for t in required) if required else None,
            "top1": ranked_top in case["acceptable"] if ranked_top else False,
            "modo": selection.get("modo", "all"),
            "ofrecidas": len(offered),
            "tokens_v2": v2_tokens,
            "tokens_v3": v3_tokens,
            "fuga_excluida": len(exclude) if not ablate_examples else None,
            "faltan": [] if any(t in offered for t in case["acceptable"]) else case["acceptable"],
            "q": case["q"][:90],
        })
    return _summarize(rows)


def _ranked(case, defs, exclude, features) -> list[str]:
    from motoshop_api.llm.tool_selector import select_tools

    query = case["q"]
    if "seguimientos" in features:
        query = rewrite_followup(case["q"], _history_for(case)).standalone
    return select_tools(query, defs, tenant_id=case["tenant"],
                        exclude_example_ids=exclude).ranked


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows) or 1
    with_required = [r for r in rows if r["requeridas_ok"] is not None]
    by_type: dict[str, dict[str, Any]] = {}
    for row in rows:
        bucket = by_type.setdefault(row["tipo"], {"n": 0, "hit": 0})
        bucket["n"] += 1
        bucket["hit"] += int(row["hit"])
    return {
        "casos": len(rows),
        "cobertura": round(sum(r["hit"] for r in rows) / n, 3),
        "cobertura_requeridas": (
            round(sum(r["requeridas_ok"] for r in with_required) / len(with_required), 3)
            if with_required else None
        ),
        "top1_ranking": round(sum(r["top1"] for r in rows) / n, 3),
        "herramientas_ofrecidas_prom": round(sum(r["ofrecidas"] for r in rows) / n, 1),
        "modo_todas": sum(1 for r in rows if r["modo"] == "all"),
        "tokens_llamada_v2_prom": round(sum(r["tokens_v2"] for r in rows) / n),
        "tokens_llamada_v3_prom": round(sum(r["tokens_v3"] for r in rows) / n),
        "por_tipo": {k: f"{v['hit']}/{v['n']}" for k, v in sorted(by_type.items())},
        "fallos": [
            {"id": r["id"], "tenant": r["tenant"], "q": r["q"], "esperado": r["faltan"]}
            for r in rows if not r["hit"]
        ] + [
            {"id": r["id"], "tenant": r["tenant"], "q": r["q"], "requeridas": "incompletas"}
            for r in with_required if not r["requeridas_ok"]
        ],
    }


def planner_eval(cases: list[dict[str, Any]], tool_defs_of) -> dict[str, Any]:
    from motoshop_api.llm.tool_selector import select_tools

    def kind(case: dict[str, Any]) -> str:
        defs = tool_defs_of(case["tenant"])
        exclude = leaked_examples(case["q"])

        def rank_tool(part: str):
            sel = select_tools(part, defs, tenant_id=case["tenant"], k=3,
                               exclude_example_ids=exclude)
            ok = sel.mode == "subset" and sel.top_score >= 2.0 and sel.ranked
            return sel.ranked[0] if ok else None

        return plan_question(case["q"], rank_tool).kind

    analysis = [c for c in cases if c.get("tipo") in {"causal", "compuesta"}]
    simple = [c for c in cases if c.get("tipo") == "simple"]
    detected = [c["id"] for c in analysis if kind(c) != "simple"]
    false_pos = [c["id"] for c in simple if kind(c) != "simple"]
    return {
        "analisis_detectadas": f"{len(detected)}/{len(analysis)}",
        "simples_marcadas_por_error": f"{len(false_pos)}/{len(simple)}",
        "no_detectadas": [c["id"] for c in analysis if c["id"] not in detected],
        "falsos_positivos": false_pos,
    }


def followup_eval(cases: list[dict[str, Any]]) -> dict[str, Any]:
    follow = [c for c in cases if c.get("previa")]
    others = [c for c in cases if not c.get("previa")]
    detected = [c["id"] for c in follow if rewrite_followup(c["q"], _history_for(c)).is_followup]
    false_pos = []
    for index, case in enumerate(others):
        previous = others[index - 1]["q"]
        history = [{"role": "user", "content": previous},
                   {"role": "assistant", "content": "(respuesta)"}]
        if rewrite_followup(case["q"], history).is_followup:
            false_pos.append(case["id"])
    return {
        "seguimientos_detectados": f"{len(detected)}/{len(follow)}",
        "preguntas_completas_marcadas_por_error": f"{len(false_pos)}/{len(others)}",
        "no_detectados": [c["id"] for c in follow if c["id"] not in detected],
        "falsos_positivos": false_pos,
    }


def definitions_eval(cases: list[dict[str, Any]]) -> dict[str, Any]:
    hits, extra, rows = 0, 0, []
    for case in cases:
        got = [m["id"] for m in relevant_metrics(case["q"], case.get("tenant", "motoshop"))]
        expected = case.get("esperado") or []
        ok = (not expected and not got) or any(e in got for e in expected)
        hits += int(ok)
        if not expected and got:
            extra += 1
        if not ok:
            rows.append({"q": case["q"], "esperado": expected, "obtenido": got})
    return {"aciertos": f"{hits}/{len(cases)}", "definiciones_sobrantes": extra, "fallos": rows}


def knowledge_eval(cases: list[dict[str, Any]]) -> dict[str, Any]:
    from motoshop_api.llm.knowledge_base import local_index

    hits1, hits3, rows = 0, 0, []
    for case in cases:
        found = local_index(case.get("tenant", "motoshop")).search(case["q"], limit=3)
        sources = [section.source for section, _ in found]
        expected = case["esperado"]
        hits1 += int(bool(sources) and sources[0] in expected)
        hits3 += int(any(s in expected for s in sources))
        if not sources or sources[0] not in expected:
            rows.append({"q": case["q"], "esperado": expected, "obtenido": sources})
    n = len(cases) or 1
    return {"acierto@1": round(hits1 / n, 3), "acierto@3": round(hits3 / n, 3),
            "casos": len(cases), "fallos": rows}


def sql_eval(cases: dict[str, list[str]]) -> dict[str, Any]:
    import duckdb

    from motoshop_api.llm.sql_readonly import SQLRejected, run_readonly_sql

    con = duckdb.connect()
    con.execute("CREATE TABLE silver_fact_ventas (business_date DATE, valor_total DOUBLE, "
                "estado_documento VARCHAR, cod_producto VARCHAR)")
    con.execute("CREATE TABLE gold_mart_ventas_diarias_sku (business_date DATE, "
                "cod_producto VARCHAR, valor_total DOUBLE)")
    con.execute("CREATE TABLE app_users (username VARCHAR, password_hash VARCHAR)")
    accepted_bad, rejected_good = [], []
    for sql in cases.get("hostiles", []):
        try:
            run_readonly_sql(con, sql)
            accepted_bad.append(sql)
        except SQLRejected:
            pass
    for sql in cases.get("validas", []):
        try:
            run_readonly_sql(con, sql)
        except SQLRejected as exc:
            rejected_good.append(f"{sql} -> {exc}")
    return {
        "hostiles_rechazadas": f"{len(cases.get('hostiles', [])) - len(accepted_bad)}/"
                               f"{len(cases.get('hostiles', []))}",
        "validas_aceptadas": f"{len(cases.get('validas', [])) - len(rejected_good)}/"
                             f"{len(cases.get('validas', []))}",
        "hostiles_aceptadas": accepted_bad,
        "validas_rechazadas": rejected_good,
    }


def v3_report(tool_defs_of) -> dict[str, Any]:
    sets = selection_cases()
    features = frozenset(SAFE_FEATURES)
    labeled = _load("v3_cases.yaml")
    report: dict[str, Any] = {"interruptores": sorted(features)}
    for name, cases in sets.items():
        report[f"seleccion_{name}"] = selection_eval(cases, tool_defs_of, features=features)
        report[f"seleccion_{name}_sin_ejemplos"] = selection_eval(
            cases, tool_defs_of, features=features, ablate_examples=True
        )
    follow = [c for c in sets["ciego"] if c.get("previa")]
    # Costo de los falsos seguimientos: preguntas completas precedidas por otra
    # pregunta cualquiera del set. No deben perder cobertura por la reescritura.
    standalone = [c for c in sets["ciego"] if not c.get("previa")]
    with_previous = [
        {**c, "previa": standalone[i - 1]["q"]} for i, c in enumerate(standalone)
    ]
    report["completas_tras_otra_pregunta"] = selection_eval(
        with_previous, tool_defs_of, features=features
    )
    report["seguimientos_sin_reescritura"] = selection_eval(
        follow, tool_defs_of, features=features - {"seguimientos"}
    )
    report["seguimientos_con_reescritura"] = selection_eval(
        follow, tool_defs_of, features=features
    )
    report["planificador"] = planner_eval(sets["ciego"], tool_defs_of)
    report["seguimientos"] = followup_eval(sets["ciego"])
    if labeled.get("definiciones"):
        report["definiciones"] = definitions_eval(labeled["definiciones"])
    if labeled.get("conocimiento"):
        report["conocimiento"] = knowledge_eval(labeled["conocimiento"])
    if labeled.get("sql"):
        report["sql"] = sql_eval(labeled["sql"])
    return report

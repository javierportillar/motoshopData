"""Evaluación con el modelo real y la DuckDB real, sin escribir nada.

Se corre en un nodo (donde están la DuckDB y las credenciales del modelo):

    .venv/Scripts/python.exe evals/run_live.py --tenant masvital --reps 3 \
        --out evals/results/live-masvital-<fecha>.json
    .venv/Scripts/python.exe evals/run_live.py --tenant masvital --reps 3 \
        --compare evals/results/live-masvital-<fecha-anterior>.json

A/B del asistente v3 (misma DuckDB, mismo modelo, solo cambian los interruptores):

    .venv/Scripts/python.exe evals/run_live.py --tenant motoshop --conjunto todo --reps 2 \
        --features none --out evals/results/ab-motoshop-v2.json
    .venv/Scripts/python.exe evals/run_live.py --tenant motoshop --conjunto todo --reps 2 \
        --features all --out evals/results/ab-motoshop-v3.json \
        --compare evals/results/ab-motoshop-v2.json

--conjunto ciego corre además las preguntas ciegas de evals/holdout_v3.yaml
(las de seguimiento hacen primero la pregunta previa en la misma conversación).

- Copia la DuckDB del negocio a una carpeta temporal y consulta la copia: no
  compite con la API ni con el pipeline.
- Guarda las conversaciones en memoria: no escribe en Supabase ni en SQLite.
- Los puntajes son deterministas (sin juez LLM): estado, tool esperada, tools
  prohibidas, tope de llamadas, llamadas repetidas, archivo, latencia, tokens
  y cifras sin respaldo.
- Evaluación por capas (guía de agentes del curso): además del resultado,
  la trayectoria: si la primera tool fue la esperada, en qué posición llegó
  la esperada (MRR) y qué parte de las tools usadas eran necesarias.
- `--compare` empareja caso por caso (promedio de las repeticiones) y da un
  intervalo de confianza del 95 % por bootstrap: si cruza cero, la
  diferencia no está demostrada.
- Cada caso trae `baseline`: lo que pasó con esa misma pregunta en producción
  antes de los cambios. La comparación más justa es `--compare` contra otra
  corrida de este script, porque los datos cambian con los días.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402

from motoshop_api.llm.client import get_llm_client  # noqa: E402
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository  # noqa: E402
from motoshop_api.llm.qa_chat import ConversationManager, QAChat  # noqa: E402
from motoshop_api.llm.tools import ToolExecutor  # noqa: E402
from motoshop_api.metrics.repo_duckdb import _make_db_path  # noqa: E402


class _CountingLLM:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.tokens_cached = 0

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        result = self.inner.complete_with_tools(messages, tools, **kwargs)
        self.tokens_in += int(result.get("tokens_input") or 0)
        self.tokens_out += int(result.get("tokens_output") or 0)
        self.tokens_cached += int(result.get("tokens_cached") or 0)
        return result


class _RecordingToolExecutor(ToolExecutor):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[str, dict]] = []

    def run(self, name: str, args: dict) -> dict:
        self.calls.append((name, dict(args)))
        return super().run(name, args)


def _copy_duckdb(tenant: str, workdir: Path, source: Path | None = None) -> Path:
    source = Path(source or _make_db_path(tenant))
    if not source.exists():
        raise SystemExit(f"No existe la DuckDB de {tenant} en {source}")
    target = workdir / source.name
    shutil.copy2(source, target)
    return target


def _holdout_cases(tenant: str) -> list[dict]:
    """Preguntas ciegas en el formato de los casos en vivo."""
    import yaml

    path = Path(__file__).resolve().parent / "holdout_v3.yaml"
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out = []
    for case in data.get("casos", []):
        if case.get("tenant") != tenant:
            continue
        out.append({
            "id": case["id"], "tenant": tenant, "q": case["q"],
            "expect_tools": case.get("acceptable") or [],
            "previa": case.get("previa"), "tipo": case.get("tipo"),
        })
    return out


def run_case(case: dict, duckdb_path: Path, features: str = "none") -> dict[str, Any]:
    executor = _RecordingToolExecutor(duckdb_path=str(duckdb_path), tenant=case["tenant"])
    llm = _CountingLLM(get_llm_client())
    repo = InMemoryConversationRepository()
    chat = QAChat(
        llm, ConversationManager(), executor, harness.tenant_tool_defs(case["tenant"]),
        tenant_id=case["tenant"], user_id="eval-live", repository=repo, features=features,
    )
    conversation_id = None
    if case.get("previa"):
        # Seguimiento: primero la pregunta previa, en la misma conversación.
        try:
            first = chat.chat(case["previa"])
            conversation_id = first.get("conversation_id")
        except Exception:  # noqa: BLE001 - se mide la segunda pregunta
            conversation_id = None
        executor.calls.clear()
        llm.calls = llm.tokens_in = llm.tokens_out = llm.tokens_cached = 0
    started = time.monotonic()
    error = None
    try:
        reply = (chat.chat(case["q"], conversation_id=conversation_id)
                 if conversation_id else chat.chat(case["q"]))
    except Exception as exc:  # proveedor caído: cuenta como no disponible
        reply = {"status": "unavailable", "text": "", "attachments": []}
        error = type(exc).__name__
    ms = int((time.monotonic() - started) * 1000)
    rows = [row for messages in repo._messages.values() for row in messages]
    assistant = [row for row in rows if row.get("role") == "assistant"]
    trace = harness._trace_from_row(assistant[-1]) if assistant else None
    names = [name for name, _ in executor.calls]
    keys = [
        f"{name}:{json.dumps(args, sort_keys=True, default=str)}" for name, args in executor.calls
    ]
    expected = set(case.get("expect_tools") or [])
    forbidden = set(case.get("forbid_tools") or [])
    # Capa de trayectoria. search_products y get_data_freshness son de apoyo:
    # no cuentan como tools sobrantes.
    helpers = {"search_products", "get_data_freshness"}
    first_hit = next((i for i, name in enumerate(names) if name in expected), None)
    working = [name for name in names if name not in helpers]
    trajectory = {
        "primera_correcta": (bool(names) and names[0] in expected) if expected else None,
        "rr": (1 / (first_hit + 1) if first_hit is not None else 0.0) if expected else None,
        "precision_tools": (
            round(sum(1 for n in working if n in expected) / len(working), 3)
            if expected and working else None
        ),
    }
    checks = {
        "respondio": reply.get("status") in {"complete", "partial", "needs_clarification", "empty"},
        "tool_esperada": bool(expected & set(names)) if expected else True,
        "sin_prohibidas": not (forbidden & set(names)),
        "dentro_del_tope": len(names) <= int(case.get("max_tool_calls") or 99),
        "sin_repetidas": len(keys) == len(set(keys)),
        "archivo": bool(reply.get("attachments")) if case.get("expect_file") else True,
    }
    return {
        "id": case["id"],
        "tenant": case["tenant"],
        "status": reply.get("status"),
        "error": error or (assistant[-1].get("error_code") if assistant else None),
        "tools": names,
        "llm_calls": llm.calls,
        "tokens_in": llm.tokens_in,
        "tokens_out": llm.tokens_out,
        "tokens_cached": llm.tokens_cached,
        "ms": ms,
        "cifras_sin_respaldo": (trace or {}).get("cifras_sin_respaldo"),
        # v4: cifras que tampoco salen de una cuenta, revisión de cifras,
        # respuesta con datos tras falla del modelo y reintentos del proveedor.
        "cifras_tras_calculo": (trace or {}).get("cifras_sin_respaldo_tras_calculo"),
        "verificacion": ((trace or {}).get("verificacion_cifras") or {}).get("aceptada"),
        "respaldo_datos": bool((trace or {}).get("respaldo_datos")),
        "reintentos": sum(
            1 for item in (trace or {}).get("llm") or [] if isinstance(item, dict)
            and item.get("reintentado")
        ),
        "checks": checks,
        "trayectoria": trajectory,
        "puntaje": round(sum(checks.values()) / len(checks), 3),
        "texto": (reply.get("text") or "")[:400],
    }


def _case_means(results: list[dict], key: str) -> dict[str, float]:
    by_case: dict[str, list[float]] = {}
    for item in results:
        if key == "tokens_total":
            value = (item.get("tokens_in") or 0) + (item.get("tokens_out") or 0)
        elif key == "tokens_sin_cache":
            value = ((item.get("tokens_in") or 0) - (item.get("tokens_cached") or 0)
                     + (item.get("tokens_out") or 0))
        else:
            value = item.get(key)
        if isinstance(value, int | float):
            by_case.setdefault(item["id"], []).append(float(value))
    return {case: statistics.mean(values) for case, values in by_case.items()}


def paired_comparison(before: list[dict], after: list[dict], key: str,
                      resamples: int = 2000, seed: int = 7) -> dict[str, Any] | None:
    """Diferencia media (después - antes) por caso, con IC 95 % por bootstrap."""
    import random

    old, new = _case_means(before, key), _case_means(after, key)
    common = sorted(set(old) & set(new))
    if len(common) < 2:
        return None
    diffs = [new[case] - old[case] for case in common]
    rng = random.Random(seed)
    means = sorted(
        statistics.mean(rng.choice(diffs) for _ in diffs) for _ in range(resamples)
    )
    return {
        "casos": len(common),
        "diferencia": round(statistics.mean(diffs), 3),
        "ic_bajo": round(means[int(0.025 * resamples)], 3),
        "ic_alto": round(means[int(0.975 * resamples) - 1], 3),
    }


def _verdict(stats: dict[str, Any], better: str) -> str:
    if stats["ic_bajo"] <= 0 <= stats["ic_alto"]:
        return "sin diferencia demostrable"
    improved = stats["ic_bajo"] > 0 if better == "mayor" else stats["ic_alto"] < 0
    return "MEJOR" if improved else "PEOR"


def summarize(results: list[dict]) -> dict[str, Any]:
    if not results:
        return {}
    def mean(key):
        values = [item[key] for item in results if isinstance(item.get(key), int | float)]
        return round(statistics.mean(values), 2) if values else None
    checks = {name: round(sum(item["checks"][name] for item in results) / len(results), 3)
              for name in results[0]["checks"]}
    def traj_mean(key):
        values = [item["trayectoria"][key] for item in results
                  if item.get("trayectoria", {}).get(key) is not None]
        return round(statistics.mean(float(v) for v in values), 3) if values else None
    ms_sorted = sorted(item["ms"] for item in results)
    p95 = ms_sorted[min(len(ms_sorted) - 1, int(round(0.95 * (len(ms_sorted) - 1))))]
    return {
        "corridas": len(results),
        "pct_primera_tool_correcta": traj_mean("primera_correcta"),
        "mrr_tool_esperada": traj_mean("rr"),
        "precision_tools": traj_mean("precision_tools"),
        "pct_no_disponible": round(
            sum(1 for item in results if item.get("status") == "unavailable") / len(results), 3),
        "tokens_total_por_caso": round(statistics.mean(
            (item.get("tokens_in") or 0) + (item.get("tokens_out") or 0) for item in results), 1),
        # Lo que se paga entero: entrada no servida desde la caché + salida.
        # v3 cambia las tools por pregunta, así que puede cachear menos que v2.
        "tokens_sin_cache_por_caso": round(statistics.mean(
            (item.get("tokens_in") or 0) - (item.get("tokens_cached") or 0)
            + (item.get("tokens_out") or 0) for item in results), 1),
        "pct_entrada_en_cache": (
            round(sum(item.get("tokens_cached") or 0 for item in results)
                  / max(1, sum(item.get("tokens_in") or 0 for item in results)), 3)
        ),
        "ms_p95": p95,
        "puntaje_promedio": mean("puntaje"),
        "pct_respondio": checks["respondio"],
        "checks": checks,
        "tools_por_caso": round(statistics.mean(len(item["tools"]) for item in results), 2),
        "llm_calls_por_caso": mean("llm_calls"),
        "tokens_in_por_caso": mean("tokens_in"),
        "ms_p50": statistics.median(item["ms"] for item in results),
        "ms_max": max(item["ms"] for item in results),
        "cifras_sin_respaldo_promedio": mean("cifras_sin_respaldo"),
        "cifras_tras_calculo_promedio": mean("cifras_tras_calculo"),
        "pct_con_cifras_tras_calculo": round(
            sum(1 for item in results if (item.get("cifras_tras_calculo") or 0) > 0)
            / len(results), 3),
        "revisiones_de_cifras": sum(1 for item in results if item.get("verificacion") is not None),
        "revisiones_aceptadas": sum(1 for item in results if item.get("verificacion") is True),
        "respuestas_con_datos_tras_falla": sum(
            1 for item in results if item.get("respaldo_datos")),
        "reintentos_del_proveedor": sum(item.get("reintentos") or 0 for item in results),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", choices=["masvital", "motoshop"], required=True)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--case", action="append", help="id de caso; se puede repetir")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--features", default="none",
                        help="Interruptores v3: none (v2), all, o lista separada por comas")
    parser.add_argument("--conjunto", choices=["live", "ciego", "todo"], default="live",
                        help="live = casos de golden_v0; ciego = holdout_v3; todo = ambos")
    parser.add_argument("--duckdb", type=Path, default=None,
                        help="DuckDB del negocio (se copia antes de usarla); por defecto la del nodo")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    pool: list[dict] = []
    if args.conjunto in {"live", "todo"}:
        pool += [c for c in harness.load_golden()["live"] if c["tenant"] == args.tenant]
    if args.conjunto in {"ciego", "todo"}:
        pool += _holdout_cases(args.tenant)
    cases = [case for case in pool if not args.case or case["id"] in args.case]
    with tempfile.TemporaryDirectory(prefix="eval-live-") as workdir:
        duckdb_path = _copy_duckdb(args.tenant, Path(workdir), args.duckdb)
        results = []
        for rep in range(args.reps):
            for case in cases:
                result = run_case(case, duckdb_path, args.features)
                result["rep"] = rep
                results.append(result)
                print(f"[{rep}] {case['id']} {result['status']:<12} puntaje={result['puntaje']} "
                      f"tools={len(result['tools'])} ms={result['ms']} "
                      f"cifras_sin_respaldo={result['cifras_sin_respaldo']}")
    report = {
        "generado": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tenant": args.tenant,
        "interruptores": args.features,
        "conjunto": args.conjunto,
        "resumen": summarize(results),
        "resultados": results,
        "baseline_produccion": {case["id"]: case.get("baseline") for case in cases},
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nResumen:", json.dumps(report["resumen"], ensure_ascii=False, indent=2))
    if args.compare:
        previous = json.loads(args.compare.read_text(encoding="utf-8"))["resumen"]
        print("\nComparación (antes -> ahora):")
        for key, value in report["resumen"].items():
            if key != "checks":
                print(f"  {key:<30} {previous.get(key)!s:>10} -> {value}")
        before_all = json.loads(args.compare.read_text(encoding="utf-8"))["resultados"]
        print("\nComparación pareada por caso (ahora - antes, IC 95 % bootstrap):")
        for key, better in (("puntaje", "mayor"), ("tokens_total", "menor"),
                            ("tokens_sin_cache", "menor"), ("ms", "menor")):
            stats = paired_comparison(before_all, results, key)
            if stats:
                print(f"  {key:<14} n={stats['casos']:<3} diferencia={stats['diferencia']:<10} "
                      f"IC95=[{stats['ic_bajo']}, {stats['ic_alto']}]  "
                      f"{_verdict(stats, better)}")
        # Casos que cambiaron: lo que hay que mirar, no el promedio.
        before = {item["id"]: item for item in before_all if item.get("rep") == 0}
        for item in (r for r in results if r["rep"] == 0):
            old = before.get(item["id"])
            if old and old["puntaje"] != item["puntaje"]:
                print(f"  CAMBIÓ {item['id']}: {old['puntaje']} -> {item['puntaje']} "
                      f"({old['tools']} -> {item['tools']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

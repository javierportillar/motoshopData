"""Evaluación con el modelo real y la DuckDB real, sin escribir nada.

Se corre en un nodo (donde están la DuckDB y las credenciales del modelo):

    .venv/Scripts/python.exe evals/run_live.py --tenant masvital --reps 3 \
        --out evals/results/live-masvital-<fecha>.json
    .venv/Scripts/python.exe evals/run_live.py --tenant masvital --reps 3 \
        --compare evals/results/live-masvital-<fecha-anterior>.json

- Copia la DuckDB del negocio a una carpeta temporal y consulta la copia: no
  compite con la API ni con el pipeline.
- Guarda las conversaciones en memoria: no escribe en Supabase ni en SQLite.
- Los puntajes son deterministas (sin juez LLM): estado, tool esperada, tools
  prohibidas, tope de llamadas, llamadas repetidas, archivo, latencia, tokens
  y cifras sin respaldo.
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

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        result = self.inner.complete_with_tools(messages, tools, **kwargs)
        self.tokens_in += int(result.get("tokens_input") or 0)
        self.tokens_out += int(result.get("tokens_output") or 0)
        return result


class _RecordingToolExecutor(ToolExecutor):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[str, dict]] = []

    def run(self, name: str, args: dict) -> dict:
        self.calls.append((name, dict(args)))
        return super().run(name, args)


def _copy_duckdb(tenant: str, workdir: Path) -> Path:
    source = Path(_make_db_path(tenant))
    if not source.exists():
        raise SystemExit(f"No existe la DuckDB de {tenant} en {source}")
    target = workdir / source.name
    shutil.copy2(source, target)
    return target


def run_case(case: dict, duckdb_path: Path) -> dict[str, Any]:
    executor = _RecordingToolExecutor(duckdb_path=str(duckdb_path), tenant=case["tenant"])
    llm = _CountingLLM(get_llm_client())
    repo = InMemoryConversationRepository()
    chat = QAChat(
        llm, ConversationManager(), executor, harness.tenant_tool_defs(case["tenant"]),
        tenant_id=case["tenant"], user_id="eval-live", repository=repo,
    )
    started = time.monotonic()
    error = None
    try:
        reply = chat.chat(case["q"])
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
        "ms": ms,
        "cifras_sin_respaldo": (trace or {}).get("cifras_sin_respaldo"),
        "checks": checks,
        "puntaje": round(sum(checks.values()) / len(checks), 3),
        "texto": (reply.get("text") or "")[:400],
    }


def summarize(results: list[dict]) -> dict[str, Any]:
    if not results:
        return {}
    def mean(key):
        values = [item[key] for item in results if isinstance(item.get(key), int | float)]
        return round(statistics.mean(values), 2) if values else None
    checks = {name: round(sum(item["checks"][name] for item in results) / len(results), 3)
              for name in results[0]["checks"]}
    return {
        "corridas": len(results),
        "puntaje_promedio": mean("puntaje"),
        "pct_respondio": checks["respondio"],
        "checks": checks,
        "tools_por_caso": round(statistics.mean(len(item["tools"]) for item in results), 2),
        "llm_calls_por_caso": mean("llm_calls"),
        "tokens_in_por_caso": mean("tokens_in"),
        "ms_p50": statistics.median(item["ms"] for item in results),
        "ms_max": max(item["ms"] for item in results),
        "cifras_sin_respaldo_promedio": mean("cifras_sin_respaldo"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", choices=["masvital", "motoshop"], required=True)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--case", action="append", help="id de caso; se puede repetir")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    cases = [
        case for case in harness.load_golden()["live"]
        if case["tenant"] == args.tenant and (not args.case or case["id"] in args.case)
    ]
    with tempfile.TemporaryDirectory(prefix="eval-live-") as workdir:
        duckdb_path = _copy_duckdb(args.tenant, Path(workdir))
        results = []
        for rep in range(args.reps):
            for case in cases:
                result = run_case(case, duckdb_path)
                result["rep"] = rep
                results.append(result)
                print(f"[{rep}] {case['id']} {result['status']:<12} puntaje={result['puntaje']} "
                      f"tools={len(result['tools'])} ms={result['ms']} "
                      f"cifras_sin_respaldo={result['cifras_sin_respaldo']}")
    report = {
        "generado": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tenant": args.tenant,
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
        # Casos que cambiaron: lo que hay que mirar, no el promedio.
        before = {item["id"]: item for item in json.loads(
            args.compare.read_text(encoding="utf-8"))["resultados"] if item.get("rep") == 0}
        for item in (r for r in results if r["rep"] == 0):
            old = before.get(item["id"])
            if old and old["puntaje"] != item["puntaje"]:
                print(f"  CAMBIÓ {item['id']}: {old['puntaje']} -> {item['puntaje']} "
                      f"({old['tools']} -> {item['tools']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

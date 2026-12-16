"""Evaluación sin modelo: contexto fijo, router y escenarios del loop.

Uso (desde motoshop-app/api):
    .venv/Scripts/python.exe evals/run_offline.py --out evals/results/offline-<etiqueta>.json
    .venv/Scripts/python.exe evals/run_offline.py --compare evals/results/offline-antes.json
    .venv/Scripts/python.exe evals/run_offline.py --features all     # asistente v3
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import offline_report  # noqa: E402


def _flat(report: dict) -> dict[str, float | int | str | None]:
    flat: dict[str, float | int | str | None] = {}
    for tenant, metrics in report["contexto_fijo"].items():
        for key in ("prompt_chars", "schema_chars", "tools", "tokens_fijos_estimados",
                    "descripcion_mas_larga", "posicion_fechas"):
            flat[f"{tenant}.{key}"] = metrics[key]
        flat[f"{tenant}.tools_nombradas_no_habilitadas"] = len(
            metrics["tools_nombradas_no_habilitadas"]
        )
        flat[f"{tenant}.descripciones_sobre_600"] = len(metrics["descripciones_sobre_600"])
    flat["router.exactitud"] = report["router"]["exactitud"]
    flat["router.aciertos"] = report["router"]["aciertos"]
    for section in ("router_control", "archivos"):
        if section in report:
            flat[f"{section}.exactitud"] = report[section]["exactitud"]
            flat[f"{section}.aciertos"] = report[section]["aciertos"]
    for item in report["escenarios"]:
        for key in ("llm_calls", "tool_ejecutadas", "tool_repetidas_identicas",
                    "chars_al_modelo_total", "chars_ultima_llamada", "status", "error_code",
                    "cifras_sin_respaldo", "tiene_traza"):
            flat[f"{item['id']}.{key}"] = item[key]
    for section, metrics in (report.get("v3") or {}).items():
        if not isinstance(metrics, dict):
            continue
        for key, value in metrics.items():
            if key != "fallos" and isinstance(value, (int, float, str)) and value is not None:
                flat[f"v3.{section}.{key}"] = value
    return flat


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--features", default="none",
                        help="Interruptores v3: none (v2), all, o lista separada por comas")
    args = parser.parse_args()
    logging.disable(logging.WARNING)

    report = offline_report(args.features)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                            encoding="utf-8")
    current = _flat(report)
    previous = _flat(json.loads(args.compare.read_text(encoding="utf-8"))) if args.compare else {}
    width = max(len(key) for key in current)
    for key, value in current.items():
        before = previous.get(key, "")
        marker = "" if not previous or before == value else "  <- cambió"
        print(f"{key:<{width}}  {before!s:>14}  {value!s:>14}{marker}")
    for section in ("router", "router_control", "archivos"):
        fails = report.get(section, {}).get("fallos", [])
        if fails:
            print(f"\n{section}, casos que fallan:")
            for item in fails:
                print(
                    f"  {item['id']} {item['tenant']}: ruta={item['got']} "
                    f"esperado={item['expect']}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

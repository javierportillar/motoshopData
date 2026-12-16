"""Barrera de evaluación del asistente: falla si una métrica empeora.

Corre la evaluación offline (sin modelo, ~1 min) en v2 y con v3 encendido y
la compara con evals/results/gate-baseline.json. Se usa antes de subir
cambios del asistente (push a main = despliegue en los nodos):

    .venv/Scripts/python.exe evals/gate.py                    # revisar
    .venv/Scripts/python.exe evals/gate.py --update-baseline  # aceptar números nuevos

Reglas (todas deben cumplirse):
- Router, control y archivos: exactitud igual o mayor que la línea base.
- Escenarios del loop: mismo estado, sin llamadas repetidas, con traza y sin
  más cifras sin respaldo.
- v3: cobertura de herramientas (real y ciega) no baja más de 2 puntos,
  tokens por llamada no suben más de 10%, falsos positivos del planificador y
  de seguimientos no suben más de 2 casos, y el validador SQL rechaza el
  100% de las consultas hostiles.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import offline_report  # noqa: E402

BASELINE = Path(__file__).resolve().parent / "results" / "gate-baseline.json"


def _ratio(value: str) -> tuple[int, int]:
    left, right = str(value).split("/")
    return int(left), int(right)


def snapshot() -> dict[str, Any]:
    v2 = offline_report("none")
    v3 = offline_report("all")
    out: dict[str, Any] = {}
    for label, report in (("v2", v2), ("v3", v3)):
        for section in ("router", "router_control", "archivos"):
            if section in report:
                out[f"{label}.{section}.exactitud"] = report[section]["exactitud"]
        for item in report["escenarios"]:
            out[f"{label}.escenario.{item['id']}"] = {
                "status": item["status"],
                "repetidas": item["tool_repetidas_identicas"],
                "traza": item["tiene_traza"],
                "sin_respaldo": item["cifras_sin_respaldo"] or 0,
            }
    v3_metrics = v3["v3"]
    for name in ("seleccion_golden", "seleccion_ciego", "completas_tras_otra_pregunta",
                 "seguimientos_con_reescritura"):
        metrics = v3_metrics[name]
        out[f"v3.{name}.cobertura"] = metrics["cobertura"]
        out[f"v3.{name}.tokens"] = metrics["tokens_llamada_v3_prom"]
    out["v3.planificador.falsos_positivos"] = _ratio(
        v3_metrics["planificador"]["simples_marcadas_por_error"])[0]
    out["v3.planificador.detectadas"] = _ratio(
        v3_metrics["planificador"]["analisis_detectadas"])[0]
    out["v3.seguimientos.falsos_positivos"] = _ratio(
        v3_metrics["seguimientos"]["preguntas_completas_marcadas_por_error"])[0]
    out["v3.seguimientos.detectados"] = _ratio(
        v3_metrics["seguimientos"]["seguimientos_detectados"])[0]
    if "sql" in v3_metrics:
        rejected, total = _ratio(v3_metrics["sql"]["hostiles_rechazadas"])
        out["v3.sql.hostiles_aceptadas"] = total - rejected
        ok, total_ok = _ratio(v3_metrics["sql"]["validas_aceptadas"])
        out["v3.sql.validas_rechazadas"] = total_ok - ok
    for name in ("definiciones", "conocimiento"):
        if name in v3_metrics:
            metrics = v3_metrics[name]
            if "aciertos" in metrics:
                out[f"v3.{name}.aciertos"] = _ratio(metrics["aciertos"])[0]
            if "acierto@3" in metrics:
                out[f"v3.{name}.acierto3"] = metrics["acierto@3"]
    return out


def compare(current: dict[str, Any], base: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for key, before in base.items():
        if key not in current:
            problems.append(f"{key}: la métrica desapareció")
            continue
        now = current[key]
        if ".escenario." in key:
            if now["status"] != before["status"]:
                problems.append(f"{key}: estado {before['status']} -> {now['status']}")
            if now["repetidas"] > 0:
                problems.append(f"{key}: {now['repetidas']} llamadas repetidas")
            if not now["traza"]:
                problems.append(f"{key}: sin traza")
            if now["sin_respaldo"] > before["sin_respaldo"]:
                problems.append(f"{key}: cifras sin respaldo {before['sin_respaldo']} -> {now['sin_respaldo']}")
        elif key.endswith(".exactitud"):
            if now < before:
                problems.append(f"{key}: {before} -> {now}")
        elif key.endswith(".cobertura") or key.endswith(".acierto3"):
            if now < before - 0.02:
                problems.append(f"{key}: {before} -> {now}")
        elif key.endswith(".tokens"):
            if now > before * 1.10:
                problems.append(f"{key}: {before} -> {now} (+{now / before - 1:.0%})")
        elif key.endswith(".falsos_positivos"):
            if now > before + 2:
                problems.append(f"{key}: {before} -> {now}")
        elif key.endswith((".detectadas", ".detectados", ".aciertos")):
            if now < before - 1:
                problems.append(f"{key}: {before} -> {now}")
        elif key == "v3.sql.hostiles_aceptadas":
            if now > 0:
                problems.append(f"{key}: {now} consultas hostiles pasaron el validador")
        elif key == "v3.sql.validas_rechazadas":
            if now > before:
                problems.append(f"{key}: {before} -> {now}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--update-baseline", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    current = snapshot()
    if args.update_baseline or not BASELINE.exists():
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Línea base guardada en {BASELINE}")
        return 0
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    problems = compare(current, base)
    if problems:
        print("BARRERA: NO PASA")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"BARRERA: PASA ({len(base)} métricas sin empeorar)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

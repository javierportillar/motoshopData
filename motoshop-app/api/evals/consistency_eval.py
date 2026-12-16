"""Consistencia entre herramientas (asistente v4), sin modelo.

Corre pares de herramientas que deberían dar la misma cifra sobre una copia de
la DuckDB de un negocio y muestra la diferencia. Las comprobaciones
«debe_coincidir» fallan si se separan más que la tolerancia; las
«informativas» son diferencias de definición documentadas en
knowledge/metricas.yaml (se miden para saber cuánto pesan).

    .venv/Scripts/python.exe evals/consistency_eval.py --tenant motoshop --duckdb RUTA
    .venv/Scripts/python.exe evals/consistency_eval.py --tenant masvital --duckdb RUTA \
        --json salida.json

Trabaja sobre una copia temporal: nunca abre la base original para escribir.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from motoshop_api.llm.tools import ToolExecutor  # noqa: E402
from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo  # noqa: E402

TOLERANCE = 0.005  # 0,5 %: redondeos


def _months_back(reference: date, count: int) -> list[str]:
    months = []
    year, month = reference.year, reference.month
    for _ in range(count):
        months.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def _diff(a: float, b: float) -> float:
    if not a and not b:
        return 0.0
    return (a - b) / (abs(b) or 1.0)


def _check(name: str, kind: str, label: str, a: float, b: float, extra: str = "") -> dict:
    diff = _diff(a, b)
    ok = abs(diff) <= TOLERANCE
    return {
        "comprobacion": name, "tipo": kind, "caso": label,
        "a": round(a, 2), "b": round(b, 2), "diferencia_pct": round(diff * 100, 2),
        "ok": ok if kind == "debe_coincidir" else None, "nota": extra,
    }


def run(tenant: str, duckdb_path: Path) -> list[dict[str, Any]]:
    ex = ToolExecutor(duckdb_path=str(duckdb_path), tenant=tenant)
    repo = DuckDBMetricsRepo(db_path=str(duckdb_path), tenant=tenant)
    out: list[dict[str, Any]] = []
    cutoff = ex._get_valid_sales_cutoff() or ex._get_max_date()
    if cutoff is None:
        return out

    # 1. Ventas del mes: chat (get_kpis_month) contra el tablero.
    for month in _months_back(cutoff, 4):
        board = repo.get_sales_monthly(month, products_limit=1)
        board = board.model_dump() if hasattr(board, "model_dump") else dict(board)
        kpis = ex.run("get_kpis_month", {"month": month})
        out.append(_check("ventas_mes_chat_vs_tablero", "debe_coincidir", month,
                          float(kpis.get("ventas") or 0), float(board.get("total_ventas") or 0)))
        out.append(_check("facturas_mes_chat_vs_tablero", "debe_coincidir", month,
                          float(kpis.get("facturas") or 0),
                          float(board.get("total_facturas") or 0)))

    # 2. Ventas del mes entre herramientas del chat (si compare_periods está habilitada).
    months = _months_back(cutoff, 3)
    for previous, month in zip(months, months[1:], strict=False):
        compared = ex.run("compare_periods", {"period_1": previous, "period_2": month})
        if "period_2" not in compared:
            break
        kpis = ex.run("get_kpis_month", {"month": month})
        out.append(_check("ventas_mes_kpis_vs_comparacion", "debe_coincidir", month,
                          float(kpis.get("ventas") or 0),
                          float(compared["period_2"].get("ventas") or 0)))

    # 3. Compras del mes: listado por mes contra resumen de proveedores.
    purchase_cutoff = ex._get_valid_purchase_cutoff()
    if purchase_cutoff is not None:
        month = _months_back(purchase_cutoff, 2)[0]  # último mes completo
        year, mm = (int(x) for x in month.split("-"))
        last_day = (date(year + (mm == 12), mm % 12 + 1, 1) - date.resolution).isoformat()
        period = {"month": month, "date_from": f"{month}-01", "date_to": last_day,
                  "label": month}
        listing = ex.run("get_compras_periodo", {"periods": [period], "view": "summary"})
        total_listing = sum(
            float(p.get("total_compras") or 0) for p in listing.get("period_results") or []
        )
        summary = ex.run("get_proveedores_resumen",
                         {"date_from": f"{month}-01", "date_to": last_day})
        if "total_comprado" in summary:
            out.append(_check(
                "compras_mes_listado_vs_proveedores", "informativa", month, total_listing,
                float(summary.get("total_comprado") or 0),
                "get_proveedores_resumen no excluye anuladas ni duplicadas (metricas.yaml)",
            ))

    # 4. Vendedores contra ventas del mes en curso (informativa: devoluciones).
    sellers = ex.run("get_vendedor_performance", {"period": "month"})
    if sellers.get("vendedores"):
        total = sum(float(v.get("total") or 0) for v in sellers["vendedores"])
        month = str(sellers.get("desde") or "")[:7]
        kpis = ex.run("get_kpis_month", {"month": month}) if month else {}
        out.append(_check(
            "ventas_vendedores_vs_mes", "informativa", month, total,
            float(kpis.get("ventas") or 0),
            "el reparto por vendedor no resta devoluciones",
        ))

    # 5. Caja contra ventas del día de corte (informativa: la caja suma pagos).
    closure = ex.run("get_cash_closure", {"date": cutoff.isoformat()})
    today = ex.run("get_kpis_today", {})
    if closure.get("status") == "complete" and today.get("fecha") == cutoff.isoformat():
        out.append(_check(
            "caja_vs_ventas_dia", "informativa", cutoff.isoformat(),
            float(closure.get("total_dia") or 0), float(today.get("ventas") or 0),
            f"caja {closure.get('total_facturas')} facturas; suma solo los pagos registrados",
        ))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", required=True, choices=["motoshop", "masvital"])
    parser.add_argument("--duckdb", required=True, type=Path)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    if not args.duckdb.exists():
        raise SystemExit(f"No existe {args.duckdb}")
    with tempfile.TemporaryDirectory() as workdir:
        copy = Path(workdir) / args.duckdb.name
        shutil.copy2(args.duckdb, copy)
        results = run(args.tenant, copy)
    failures = [r for r in results if r["ok"] is False]
    for r in results:
        mark = {True: "OK  ", False: "FALLA", None: "info"}[r["ok"]]
        print(f"{mark} {r['comprobacion']:38s} {r['caso']:10s} "
              f"{r['a']:>16,.0f} vs {r['b']:>16,.0f}  {r['diferencia_pct']:+6.2f}%  {r['nota']}")
    if args.json:
        args.json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    must = [r for r in results if r["tipo"] == "debe_coincidir"]
    print(f"\n{args.tenant}: {len(must) - len(failures)}/{len(must)} deben coincidir y coinciden")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

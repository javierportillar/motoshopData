"""Compara la búsqueda de productos v2 contra la híbrida v3 sobre el catálogo real.

Toma productos al azar del catálogo del nodo y arma consultas como las escribe
la gente en el mostrador: el código, el nombre sin tildes, dos o tres palabras,
las palabras en otro orden, un error de tipeo, el modelo de moto con o sin
espacio (DR150 / DR 150) y un sinónimo (balinera / rodamiento). Para cada una
mide si el producto buscado sale primero (acierto@1) o entre los cinco
primeros (acierto@5). Si dos productos tienen exactamente el mismo nombre,
cualquiera de los dos cuenta como acierto.

Solo lee: copia el DuckDB a una carpeta temporal y consulta la copia, así no
deja abierto el archivo que publica el pipeline.

    .venv/Scripts/python.exe evals/product_search_eval.py --tenant motoshop
    .venv/Scripts/python.exe evals/product_search_eval.py --tenant masvital --muestra 300
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from motoshop_api.llm.lexical import stem, strip_accents  # noqa: E402
from motoshop_api.llm.product_search import _SYNONYMS  # noqa: E402

_MODEL = re.compile(r"^([A-Za-z]{1,5})(\d{2,4})$")
_SPACED_MODEL = re.compile(r"\b([A-Za-z]{1,5}) (\d{2,4})\b")
_WORD = re.compile(r"[A-Za-zÁÉÍÓÚÑáéíóúñ0-9]+")
_FILLER = {"de", "del", "la", "el", "los", "las", "para", "con", "y", "x", "a", "en", "ref"}


def _norm(text: str) -> str:
    return " ".join(strip_accents(str(text or "")).lower().split())


def _words(name: str) -> list[str]:
    return [w for w in _WORD.findall(name) if w.lower() not in _FILLER]


def _partial(words: list[str]) -> list[str]:
    """Primera palabra (el tipo de repuesto) + modelo o la palabra más larga."""
    if len(words) < 3:
        return words
    first = words[0]
    model = next((w for w in words[1:] if _MODEL.match(w) or any(c.isdigit() for c in w)), None)
    longest = max((w for w in words[1:] if w.isalpha()), key=len, default=None)
    chosen = [first] + [w for w in (model, longest) if w and w != first]
    seen: list[str] = []
    for w in chosen:
        if w not in seen:
            seen.append(w)
    return seen[:3]


def _typo(word: str, rng: random.Random) -> str:
    if len(word) < 5:
        return word
    i = rng.randint(1, len(word) - 3)
    return word[:i] + word[i + 1] + word[i] + word[i + 2:]


def queries_for(code: str, name: str, rng: random.Random) -> dict[str, str]:
    words = _words(name)
    out: dict[str, str] = {}
    if code:
        out["codigo"] = code
    if not words:
        return out
    out["nombre_sin_tildes"] = _norm(name)
    part = _partial(words)
    if len(part) >= 2:
        out["dos_tres_palabras"] = " ".join(part).lower()
        out["otro_orden"] = " ".join(reversed(part)).lower()
    alpha = [w for w in part if w.isalpha() and len(w) >= 5]
    if alpha:
        target = max(alpha, key=len)
        out["error_tipeo"] = " ".join(_typo(w, rng) if w == target else w for w in part).lower()
    for w in words:
        m = _MODEL.match(w)
        if m:
            out["modelo_con_espacio"] = " ".join(
                f"{m.group(1)} {m.group(2)}" if x == w else x for x in part
            ).lower()
            break
    else:
        spaced = _SPACED_MODEL.search(name)
        if spaced:
            joined = name[: spaced.start()] + spaced.group(1) + spaced.group(2) + name[spaced.end():]
            out["modelo_con_espacio"] = " ".join(_partial(_words(joined))).lower()
    for w in part:
        key = stem(strip_accents(w.lower()))
        group = _SYNONYMS.get(key)
        if group:
            alternatives = sorted(g for g in group if g != key)
            if alternatives:
                swap = rng.choice(alternatives)
                out["sinonimo"] = " ".join(swap if x == w else x for x in part).lower()
            break
    return out


def run(tenant: str, db_path: Path, sample: int, seed: int) -> dict[str, Any]:
    from motoshop_api.llm.tools import ToolExecutor

    executor = ToolExecutor(tenant=tenant, duckdb_path=str(db_path))
    rows = executor._con.execute(
        "SELECT cod_producto, nombre_producto FROM silver_dim_producto "
        "WHERE nombre_producto IS NOT NULL AND trim(nombre_producto) <> ''"
    ).fetchall()
    by_name: dict[str, set[str]] = defaultdict(set)
    for code, name in rows:
        by_name[_norm(name)].add(str(code).strip())
    rng = random.Random(seed)
    picked = rng.sample(rows, min(sample, len(rows)))

    stats: dict[str, dict[str, dict[str, float]]] = {}
    examples: list[dict[str, Any]] = []
    timing = {"v2": 0.0, "v3": 0.0}
    calls = 0
    for code, name in picked:
        code = str(code).strip()
        accepted = by_name[_norm(name)] | {code}
        for kind, query in queries_for(code, str(name), rng).items():
            row: dict[str, Any] = {"tipo": kind, "q": query, "esperado": code}
            for label, features in (("v2", ()), ("v3", ("productos_hibrido",))):
                executor.features = features
                started = time.perf_counter()
                result = executor.search_products(query, limit=5)
                timing[label] += time.perf_counter() - started
                got = [str(p["codigo"]).strip() for p in result.get("productos", [])]
                rank = next((i + 1 for i, c in enumerate(got) if c in accepted), None)
                bucket = stats.setdefault(kind, {}).setdefault(
                    label, {"n": 0, "a1": 0, "a5": 0, "mrr": 0.0, "vacio": 0})
                bucket["n"] += 1
                bucket["a1"] += int(rank == 1)
                bucket["a5"] += int(rank is not None)
                bucket["mrr"] += 1 / rank if rank else 0
                bucket["vacio"] += int(not got)
                row[label] = rank
            calls += 1
            if row["v2"] != row["v3"] and len(examples) < 40:
                examples.append(row)

    def summarize(bucket: dict[str, float]) -> dict[str, float]:
        n = bucket["n"] or 1
        return {"casos": int(bucket["n"]), "acierto@1": round(bucket["a1"] / n, 3),
                "acierto@5": round(bucket["a5"] / n, 3), "mrr": round(bucket["mrr"] / n, 3),
                "sin_resultado": round(bucket["vacio"] / n, 3)}

    total = {"v2": defaultdict(float), "v3": defaultdict(float)}
    por_tipo = {}
    for kind, labels in stats.items():
        por_tipo[kind] = {label: summarize(b) for label, b in labels.items()}
        for label, b in labels.items():
            for key, value in b.items():
                total[label][key] += value
    return {
        "negocio": tenant,
        "productos_catalogo": len(rows),
        "productos_muestra": len(picked),
        "consultas": calls,
        "total": {label: summarize(b) for label, b in total.items()},
        "por_tipo": por_tipo,
        "ms_por_busqueda": {k: round(v * 1000 / max(calls, 1), 1) for k, v in timing.items()},
        "diferencias": examples,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", required=True, choices=("motoshop", "masvital"))
    parser.add_argument("--duckdb", type=Path, default=None,
                        help="Por defecto, el DuckDB que usa la API para ese negocio")
    parser.add_argument("--muestra", type=int, default=200)
    parser.add_argument("--semilla", type=int, default=7)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    logging.disable(logging.WARNING)

    if args.duckdb is None:
        from motoshop_api.metrics.repo_duckdb import _make_db_path

        args.duckdb = Path(_make_db_path(args.tenant))
    if not args.duckdb.exists():
        print(f"No existe el DuckDB: {args.duckdb}")
        return 2
    with tempfile.TemporaryDirectory(prefix="eval_busqueda_") as tmp:
        copy = Path(tmp) / "catalogo.duckdb"
        shutil.copy2(args.duckdb, copy)
        report = run(args.tenant, copy, args.muestra, args.semilla)
        from motoshop_api.metrics import repo_duckdb

        for proxy in list(getattr(repo_duckdb, "_connection_proxies", {}).values()):
            close = getattr(proxy, "close", None)
            if callable(close):
                close()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("negocio", "productos_catalogo", "consultas",
                                              "total", "ms_por_busqueda")}, ensure_ascii=False))
    for kind, labels in report["por_tipo"].items():
        v2, v3 = labels["v2"], labels["v3"]
        print(f"{kind:20s} n={v2['casos']:4d}  @1 {v2['acierto@1']:.2f} -> {v3['acierto@1']:.2f}"
              f"   @5 {v2['acierto@5']:.2f} -> {v3['acierto@5']:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

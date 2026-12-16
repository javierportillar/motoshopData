"""Búsqueda híbrida de productos (interruptor productos_hibrido).

La búsqueda v2 (`_product_match_score`) es estricta: exige que TODAS las
palabras de la consulta aparezcan (con typos leves). Falla cuando el cliente
dice la cosa con otra palabra ("manija" y el catálogo dice "MANIGUETA"), une
o separa el modelo de la moto ("DR150" frente a "DR 150") o agrega palabras
que el nombre no tiene ("caja de cadena para la DR 150").

Orden conservador, para no empeorar nunca lo que v2 ya encontraba:
1. Código exacto.
2. La lista de v2, con su mismo puntaje y su desempate por existencia.
   Si la consulta tiene variantes (sinónimo del oficio, modelo de moto con o
   sin espacio), el puntaje de cada producto es el mejor entre la consulta
   original y sus variantes: un producto solo puede subir, nunca bajar.
3. Solo si v2 trae menos de lo pedido: coincidencias aproximadas por BM25
   (nombre, código, proveedor, grupo) que cubran al menos la mitad de los
   conceptos de la consulta, marcadas como aproximadas.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

from motoshop_api.llm.lexical import BM25Index, stem, strip_accents

# Equivalencias de palabra (no de frase), conservadoras: solo variantes que
# en el mostrador significan lo mismo.
_SYNONYM_GROUPS = [
    {"manija", "manigueta", "maneta", "manilla"},
    {"llanta", "neumatico", "cubierta"},
    {"aceite", "lubricante"},
    {"espejo", "retrovisor"},
    {"direccional", "intermitente"},
    {"bombillo", "bombilla", "foco"},
    {"empaque", "junta", "empaquetadura"},
    {"rin", "aro"},
    {"tensor", "templador"},
    {"balinera", "rodamiento", "rulimán", "ruliman"},
    {"reten", "retenedor"},
    {"guaya", "cable"},
    {"pito", "bocina", "claxon"},
    {"stop", "calavera"},
    {"proteina", "whey"},
    {"colageno", "collagen"},
    {"creatina", "creatine"},
    {"vitamina", "vit"},
]
_SYNONYMS: dict[str, set[str]] = {}
for _group in _SYNONYM_GROUPS:
    _stems = {stem(strip_accents(word)) for word in _group}
    for _word in _stems:
        _SYNONYMS[_word] = _stems

_STOP = {
    "a", "al", "con", "cual", "como", "de", "del", "detalle", "dame", "el", "en", "esta",
    "informacion", "la", "las", "los", "me", "para", "por", "producto", "productos", "que",
    "sobre", "un", "una", "y", "o", "hay", "tenemos", "tienen", "busca", "buscar", "precio",
    "stock", "cuanto", "cuantos", "vale", "cuesta", "referencia", "ref", "moto", "motos",
}
_TOKEN = re.compile(r"[a-z0-9]+")
_ALPHA_NUM = re.compile(r"^([a-z]{1,5})(\d{2,4})$")


def _base_tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(strip_accents(text)) if t not in _STOP]


def _with_model_variants(raw: list[str]) -> list[str]:
    """DR150 <-> DR 150, NKD125 <-> NKD 125, 20W50 se queda igual."""
    out: list[str] = []
    for index, token in enumerate(raw):
        out.append(token)
        match = _ALPHA_NUM.match(token)
        if match:
            out.extend(match.groups())
        if (
            index + 1 < len(raw) and token.isalpha() and 1 <= len(token) <= 5
            and raw[index + 1].isdigit() and 2 <= len(raw[index + 1]) <= 4
        ):
            out.append(token + raw[index + 1])
    return out


def doc_terms(text: str) -> list[str]:
    return [stem(t) for t in _with_model_variants(_base_tokens(text))]


def query_groups(query: str) -> list[set[str]]:
    """Cada concepto de la consulta con sus variantes aceptadas."""
    raw = _base_tokens(query)
    groups: list[set[str]] = []
    skip_next = False
    for index, token in enumerate(raw):
        if skip_next:
            skip_next = False
            continue
        nxt = raw[index + 1] if index + 1 < len(raw) else ""
        if token.isalpha() and 1 <= len(token) <= 5 and nxt.isdigit() and 2 <= len(nxt) <= 4:
            # "dr 150" es un solo concepto: el modelo.
            groups.append({token + nxt})
            skip_next = True
            continue
        match = _ALPHA_NUM.match(token)
        if match:
            groups.append({token})
            continue
        stemmed = stem(token)
        groups.append(set(_SYNONYMS.get(stemmed, {stemmed})))
    return groups


_SYNONYM_WORDS: dict[str, list[str]] = {}
for _group in _SYNONYM_GROUPS:
    _plain = sorted({strip_accents(word) for word in _group})
    for _word in _plain:
        _SYNONYM_WORDS[stem(_word)] = _plain
MAX_VARIANTS = 6


def query_variants(query: str) -> list[str]:
    """La consulta y sus variantes: sinónimos del oficio y modelo con/sin espacio."""
    raw = _TOKEN.findall(strip_accents(str(query or "")))
    variants: list[str] = []

    def add(tokens: list[str]) -> None:
        text = " ".join(tokens)
        if text and text not in variants:
            variants.append(text)

    add(raw)
    joined: list[str] = []
    split: list[str] = []
    skip = False
    for index, token in enumerate(raw):
        if skip:
            skip = False
            continue
        nxt = raw[index + 1] if index + 1 < len(raw) else ""
        if token.isalpha() and 1 <= len(token) <= 5 and nxt.isdigit() and 2 <= len(nxt) <= 4:
            joined.append(token + nxt)
            split.extend([token, nxt])
            skip = True
            continue
        match = _ALPHA_NUM.match(token)
        split.extend(match.groups() if match else [token])
        joined.append(token)
    add(joined)
    add(split)
    for index, token in enumerate(raw):
        for alternative in _SYNONYM_WORDS.get(stem(token), []):
            if alternative != token:
                add([*raw[:index], alternative, *raw[index + 1:]])
    return variants[:MAX_VARIANTS]


def hybrid_rank(
    query: str,
    rows: Sequence[Sequence[Any]],
    *,
    text_of: Callable[[Sequence[Any]], str],
    fuzzy_score: Callable[[str, str], float],
    code_index: int = 0,
    min_coverage: float = 0.5,
    tiebreak: Callable[[Sequence[Any]], float] | None = None,
    limit: int = 10,
) -> list[tuple[int, float, float]]:
    """Posiciones de `rows` ordenadas: (índice, puntaje, similitud_v2).

    similitud_v2 > 0 significa que v2 (o una variante de la consulta) lo
    encontró; 0 es una coincidencia aproximada de relleno.
    """
    query = str(query or "").strip()
    if not query:
        return []
    tie = tiebreak or (lambda _row: 0.0)

    def tie_value(position: int) -> float:
        try:
            return float(tie(rows[position]) or 0)
        except (TypeError, ValueError):
            return 0.0

    exact = [i for i, row in enumerate(rows)
             if str(row[code_index] or "").strip().lower() == query.lower()]
    variants = query_variants(query)
    texts = [text_of(row) for row in rows]
    fuzzy: list[tuple[int, float]] = []
    for index, text in enumerate(texts):
        score = fuzzy_score(query, text)
        for variant in variants[1:]:
            score = max(score, fuzzy_score(variant, text))
        if score > 0:
            fuzzy.append((index, score))
    # Mismo orden que v2: similitud y, a igual similitud, más existencia.
    fuzzy.sort(key=lambda item: (item[1], tie_value(item[0])), reverse=True)

    ordered: list[tuple[int, float, float]] = []
    seen: set[int] = set()
    for position in exact:
        ordered.append((position, 1.0, max(dict(fuzzy).get(position, 0.0), 1.0)))
        seen.add(position)
    for position, score in fuzzy:
        if position not in seen:
            ordered.append((position, round(score, 5), score))
            seen.add(position)
    if len(ordered) >= limit:
        return ordered

    groups = query_groups(query)
    if not groups:
        return ordered
    expanded = sorted({term for group in groups for term in group})
    index = BM25Index()
    doc_sets: list[set[str]] = []
    for position, text in enumerate(texts):
        terms = doc_terms(text)
        doc_sets.append(set(terms))
        index.ids.append(str(position))
        counts = Counter(terms)
        index._docs.append(counts)
        index._lengths.append(sum(counts.values()))
        index._df.update(counts.keys())
    index.finalize()
    needed = max(1, round(len(groups) * min_coverage + 1e-9))
    approximate: list[tuple[int, float]] = []
    for item_id, bm25 in index.search(expanded, limit=200):
        position = int(item_id)
        if position in seen:
            continue
        if sum(1 for group in groups if group & doc_sets[position]) >= needed:
            approximate.append((position, bm25))
    approximate.sort(key=lambda item: (round(item[1], 3), tie_value(item[0])), reverse=True)
    for position, bm25 in approximate:
        ordered.append((position, round(min(bm25, 99.0) / 1000, 5), 0.0))
    return ordered

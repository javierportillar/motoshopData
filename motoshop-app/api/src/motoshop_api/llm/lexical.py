"""Recuperación léxica en español sin dependencias: normalización, BM25 y RRF.

Es la base de toda la recuperación del asistente v3 (definiciones de métricas,
ejemplos, selección de tools, documentos y productos). Se eligió léxica y en
proceso a propósito:

- Los nodos son PCs Windows con poca RAM y el auto-pull no instala paquetes:
  nada de modelos locales ni librerías nuevas.
- Los corpus son chicos (decenas a miles de entradas): BM25 en memoria tarda
  milisegundos y se puede medir sin red ni costo.
- Donde existen embeddings (productos y documentos en Supabase) se fusionan
  con esta señal por posición (RRF), no por puntaje: las escalas no se comparan.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

# Palabras que no distinguen una pregunta de otra. Se quedan las que sí
# cargan significado en este dominio (hoy, ayer, mes, año, más, menos, sin).
_STOPWORDS = frozenset(
    """
    a al algo algun alguna algunas alguno algunos ante antes aqui asi aun cada como con
    contra cual cuales cualquier cuando de del desde donde dos durante e el ella ellas
    ellos en entre era eran es esa esas ese eso esos esta estan estas este esto estos
    fue fueron ha han hasta hay la las le les lo los me mi mis muy ni no nos nuestra
    nuestro o os otra otro para pero por porque pues que quien se sea segun ser si
    sido sobre son su sus tambien te tengo tenemos tiene tienen ti tu tus un una unas
    uno unos y ya yo usted ustedes favor dame dime decime deme muestrame mostrame
    pasame pasamelo quiero quisiera necesito puedes podes podrias puede gustaria
    saber ver hacer haz hace hacia cuanto cuanta cuantos cuantas
    todo toda todos todas gracias hola listo vale bueno
    """.split()
)

_PLURAL_ES_BEFORE = frozenset("rlndsjz")
_SUFFIXES = (
    "amientos", "imientos", "aciones", "iciones", "amiento", "imiento", "idades",
    "mente", "acion", "icion", "idad", "ando", "iendo", "adas", "idas", "ados",
    "idos", "ada", "ida", "ado", "ido", "ar", "er", "ir",
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def strip_accents(text: str) -> str:
    return (
        unicodedata.normalize("NFKD", str(text or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )


def stem(token: str) -> str:
    """Raíz liviana: plural, sufijos frecuentes y vocal final.

    No pretende ser Snowball; busca que "vendidos", "vender" y "vendido"
    caigan juntos, y que "proveedores" sea "proveedor". Los códigos
    alfanuméricos (SKU, 20w50) no se tocan.
    """
    if any(ch.isdigit() for ch in token) or len(token) <= 3:
        return token
    word = token
    if word.endswith("es") and len(word) >= 5 and word[-3] in _PLURAL_ES_BEFORE:
        word = word[:-2]
    elif word.endswith("s") and len(word) >= 4:
        word = word[:-1]
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[: -len(suffix)]
            break
    if len(word) >= 5 and word[-1] in "aeo":
        word = word[:-1]
    return word


def tokens(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """Tokens normalizados (sin tildes, minúsculas) y con raíz."""
    raw = _TOKEN_RE.findall(strip_accents(text))
    return [stem(tok) for tok in raw if keep_stopwords or tok not in _STOPWORDS]


@dataclass
class BM25Index:
    """BM25 clásico (k1=1.2, b=0.75) sobre documentos ya tokenizados."""

    k1: float = 1.2
    b: float = 0.75
    ids: list[str] = field(default_factory=list)
    _docs: list[Counter] = field(default_factory=list)
    _lengths: list[int] = field(default_factory=list)
    _df: Counter = field(default_factory=Counter)
    _avg_len: float = 0.0

    @classmethod
    def build(cls, items: Iterable[tuple[str, str]], **kwargs) -> BM25Index:
        index = cls(**kwargs)
        for item_id, text in items:
            index.add(item_id, text)
        index.finalize()
        return index

    def add(self, item_id: str, text: str) -> None:
        counts = Counter(tokens(text))
        self.ids.append(item_id)
        self._docs.append(counts)
        self._lengths.append(sum(counts.values()))
        self._df.update(counts.keys())

    def finalize(self) -> None:
        self._avg_len = (sum(self._lengths) / len(self._lengths)) if self._lengths else 0.0

    def __len__(self) -> int:
        return len(self.ids)

    def idf(self, term: str) -> float:
        n = len(self.ids)
        df = self._df.get(term, 0)
        return math.log(1.0 + (n - df + 0.5) / (df + 0.5))

    def scores(self, query: str | Sequence[str]) -> dict[str, float]:
        query_terms = tokens(query) if isinstance(query, str) else list(query)
        if not query_terms or not self.ids:
            return {}
        out: dict[str, float] = {}
        avg = self._avg_len or 1.0
        for position, counts in enumerate(self._docs):
            score = 0.0
            length = self._lengths[position] or 1
            for term in query_terms:
                freq = counts.get(term)
                if not freq:
                    continue
                norm = freq * (self.k1 + 1) / (
                    freq + self.k1 * (1 - self.b + self.b * length / avg)
                )
                score += self.idf(term) * norm
            if score > 0:
                out[self.ids[position]] = score
        return out

    def search(self, query: str | Sequence[str], limit: int = 5) -> list[tuple[str, float]]:
        ranked = sorted(self.scores(query).items(), key=lambda item: item[1], reverse=True)
        return ranked[:limit]

    def max_possible(self, query: str | Sequence[str]) -> float:
        """Puntaje de un documento ideal: sirve para medir confianza relativa."""
        query_terms = tokens(query) if isinstance(query, str) else list(query)
        return sum(self.idf(term) * (self.k1 + 1) / (self.k1 + 1) for term in set(query_terms)
                   if term in self._df)


RRF_K = 60


def rrf(rankings: Sequence[Sequence[str]], *, k: int = RRF_K,
        weights: Sequence[float] | None = None) -> list[tuple[str, float]]:
    """Fusión por posición: cada lista aporta peso / (k + posición).

    Las listas pueden venir de señales con escalas incomparables (BM25,
    coseno, puntaje difuso): solo importa el orden dentro de cada una.
    """
    fused: dict[str, float] = {}
    for index, ranking in enumerate(rankings):
        weight = weights[index] if weights else 1.0
        for position, item_id in enumerate(ranking, start=1):
            fused[item_id] = fused.get(item_id, 0.0) + weight / (k + position)
    return sorted(fused.items(), key=lambda item: item[1], reverse=True)

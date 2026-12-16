"""Decisiones deterministas para pedidos de archivo.

Dos pedidos de archivo se resuelven sin el modelo, porque el modelo los
resolvía mal en producción (eligía un reporte fijo que no era lo pedido):

1. «Pasámelo en Excel»: el mensaje solo pide el archivo y no trae un tema
   nuevo. Se repiten las consultas del turno anterior con los argumentos
   guardados en su traza, así el archivo trae lo mismo que el usuario vio.
2. Listados completos conocidos («todos mis productos con proveedor y
   stock», «todos los proveedores que he comprado», clientes, vendedores):
   se responden con una tool fija y se adjunta su resultado.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date

# Palabras que no cambian QUÉ datos se piden: verbos de envío, pronombres,
# artículos, cortesía y nombres de formato. Si un mensaje con intención de
# archivo solo tiene estas palabras, se refiere a lo que ya se mostró.
_FILLER_WORDS = frozenset(re.split(r"\s+", """
a al algo ahi ahora anterior archivo archivos asi bajar bajalo bajamelo bajamela bajamelos
bajamelas bien calculo compartir con crea creame creamelo csv da dame damelo damela damelos
damelas de del descarga descargable descargar descargalo descargamelo docx el ella en enviame
enviamelo enviar eso esos esa esas ese esta estas este esto estos excel exporta exportalo
exportamelo exportame exportar favor formato genera generame generamelo generar gracias haz
hazme hazmelo hoja hojas igual info informacion la las lista listado listo lo los mandame
mandamelo mandar me mi mismo misma mismos mismas necesito ok para pasa pasalo pasala pasalos
pasalas pasame pasamelo pasamela pasamelos pasamelas pdf plis podes podrias pon ponlo ponmelo
pero por porfa porfavor puedes quiero quisiera resultado resultados se si tabla tambien te todo toda
todos todas tu un una uno word xls xlsx y ya
""".strip()))

_WORD_RE = re.compile(r"[a-z0-9ñ]+")


def _plain(message: str) -> str:
    folded = unicodedata.normalize("NFKD", message or "")
    return folded.encode("ascii", "ignore").decode("ascii").lower()


def is_bare_file_request(message: str) -> bool:
    """True si el mensaje solo pide «eso» en un archivo, sin tema propio."""
    words = _WORD_RE.findall(_plain(message))
    return bool(words) and all(word in _FILLER_WORDS for word in words)


@dataclass(frozen=True)
class DatasetExport:
    """Un listado completo con tool fija."""

    tool: str
    args: dict = field(default_factory=dict)
    etiqueta: str = ""


_ALL = r"(?:tod[oa]s|toda\s+la\s+lista|listado\s+complet[oa]|lista\s+complet[oa]|complet[oa])"
_PRODUCTS = re.compile(
    rf"\b{_ALL}\b.{{0,40}}\b(?:productos?|articulos?|referencias?|inventario|catalogo)\b"
    r"|\b(?:productos?|catalogo|inventario)\b.{0,60}\b(?:proveedor(?:es)?|tercero)\b"
    r".{0,60}\b(?:cantidad|stock|existencia|disponible)"
)
_SUPPLIERS = re.compile(
    rf"\b(?:{_ALL}\b.{{0,30}}\b)?(?:mis\s+|los\s+)?proveedores\b"
)
_SUPPLIER_LIST_HINT = re.compile(
    r"\b(?:tod[oa]s|lista|listado|enlista|cuantos|que\s+he\s+comprado|comprad[oa]s?|he\s+comprado)\b"
)
_CUSTOMERS = re.compile(r"\bclientes?\b")
_REPEAT = re.compile(
    r"\b(?:recurrentes?|frecuentes?|fieles?|repiten|varias\s+veces|mas\s+de\s+una\s+vez"
    r"|vuelven|habituales?)\b"
)
_SELLERS = re.compile(r"\b(?:vendedor(?:es|as?)?|cajer[oa]s?)\b")
_YEAR = re.compile(r"\b(?:desde|del|de|en)\s+(?:el\s+)?(?:ano\s+)?(20\d{2})\b")


def _date_from(text: str, default_days: int, cutoff: str | None) -> tuple[str, str]:
    end = date.fromisoformat(cutoff[:10]) if cutoff else date.today()
    match = _YEAR.search(text)
    if match:
        start = date(int(match.group(1)), 1, 1)
    elif re.search(r"\b(?:historico|siempre|todo\s+el\s+tiempo)\b", text):
        start = date(2020, 1, 1)
    else:
        start = date.fromordinal(end.toordinal() - default_days)
    return start.isoformat(), end.isoformat()


def parse_dataset_export(
    message: str,
    enabled: set[str],
    *,
    sales_cutoff: str | None = None,
    purchase_cutoff: str | None = None,
) -> DatasetExport | None:
    """Listado completo pedido en archivo, o None si no es uno conocido."""
    text = _plain(message)
    if _CUSTOMERS.search(text) and "get_clientes_recurrentes" in enabled:
        date_from, date_to = _date_from(text, 365, sales_cutoff)
        min_compras = 2 if _REPEAT.search(text) else 1
        return DatasetExport(
            "get_clientes_recurrentes",
            {"date_from": date_from, "date_to": date_to, "min_compras": min_compras, "limit": 2000},
            "clientes",
        )
    if _SELLERS.search(text) and "get_vendedor_performance" in enabled:
        return DatasetExport("get_vendedor_performance", {}, "vendedores")
    if (
        _SUPPLIERS.search(text)
        and _SUPPLIER_LIST_HINT.search(text)
        and not re.search(r"\bproductos?\b", text)
        and "get_proveedores_resumen" in enabled
    ):
        date_from, date_to = _date_from(text, 365, purchase_cutoff)
        return DatasetExport(
            "get_proveedores_resumen",
            {"date_from": date_from, "date_to": date_to},
            "proveedores",
        )
    if _PRODUCTS.search(text) and "get_listado_productos" in enabled:
        return DatasetExport("get_listado_productos", {}, "productos")
    return None

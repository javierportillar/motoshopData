"""Product codes with invisible padding in SgHermes.

Some legacy keys carry line breaks at the edges, measured on 2026-12-14:
MasVital has 16 codes like ``"7707322030250\\n"``, MotoShop has 15 like
``"\\n28GM003"``. The POS and the screens trim the code they show, so what
comes back is ``7707322030250`` / ``28GM003``. MySQL's PAD SPACE ignores
trailing spaces but not ``\\n``/``\\r``/``\\t``, so an exact
``WHERE codprod = :c`` misses.

The rule everywhere: exact match first (the PK index, the hot path); only on a
miss, look the code up again without that padding. Whatever is found is
returned with its REAL key, and every later read or write must use that key:
the stock, the kardex and the child tables point to it, not to the trimmed one.

Codes with a break in the MIDDLE (``"HD-576\\n10110121"``, 11 in MotoShop)
reach the server intact and match exactly; they are not touched here.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: ``codprod`` without CR/LF/TAB and without edge spaces, for the fallback.
CODPROD_SIN_RELLENO = "TRIM(REPLACE(REPLACE(REPLACE(codprod, :cr, ''), :lf, ''), :tab, ''))"
#: The padding characters, bound as parameters (never inlined in the SQL).
PARAMS_RELLENO = {"cr": "\r", "lf": "\n", "tab": "\t"}


def unica_coincidencia(clean: str, rows: list[dict]) -> dict | None:
    """The one row whose trimmed ``codprod`` is ``clean``, else ``None``.

    Two padded variants of the same code (``"X\\n"`` and ``"X\\r\\n"``) are
    ambiguous: nothing is returned rather than guessing which product to touch.
    """
    matches = [row for row in rows if str(row.get("codprod") or "").strip() == clean]
    if len(matches) > 1:
        logger.warning(
            "erp.codprod_ambiguo codigo=%r variantes=%r",
            clean,
            [row.get("codprod") for row in matches],
        )
        return None
    return matches[0] if matches else None


def buscar_producto_con_relleno(conn: Any, code: str, columns: str) -> dict | None:
    """Fallback after an exact miss: the product whose unpadded code is ``code``.

    ``columns`` is the SELECT list (it must include ``codprod``). Scans the
    table (~8k rows), so it only runs when the exact lookup found nothing.
    """
    from sqlalchemy import text

    clean = str(code).strip()
    if not clean:
        return None
    rows = conn.execute(
        text(
            f"SELECT {columns} FROM productos "
            f"WHERE {CODPROD_SIN_RELLENO} = :c LIMIT 2"
        ),
        {"c": clean, **PARAMS_RELLENO},
    ).fetchall()
    return unica_coincidencia(clean, [dict(r._mapping) for r in rows])


def clave_en_memoria(rows: dict[str, Any], code: Any) -> str | None:
    """Fake twin of the lookup for in-memory stores keyed by ``codprod``.

    Returns the key as stored: ``code`` itself when it exists, else the one
    padded key that trims to it.
    """
    key = str(code)
    if key in rows:
        return key
    clean = key.strip()
    if not clean:
        return None
    matches = [stored for stored in rows if str(stored).strip() == clean]
    if len(matches) > 1:
        logger.warning("erp.codprod_ambiguo codigo=%r variantes=%r", clean, matches)
        return None
    return matches[0] if matches else None

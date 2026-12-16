"""Intent parsing for explicit zero-stock replenishment shortlists."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

SUPPLIER_HINT_PATTERNS = (
    re.compile(r"\b(?:por|del?)\s+proveedor(?:a)?\s*[:=]?\s+(.+?)(?=[,;.!?]|$)"),
    re.compile(r"\bproveedor(?:a)?\s*[:=]?\s+(.+?)(?=[,;.!?]|$)"),
    re.compile(r"\b(?:siguiente|proxima)\s+compra\s+(?:a|al)\s+(.+?)(?=[,;.!?]|$)"),
    re.compile(r"\b(?:comprar|compra)\s+(?:a|al)\s+(.+?)(?=[,;.!?]|$)"),
)


@dataclass(frozen=True, slots=True)
class ReplenishmentRequest:
    target_cover_days: int = 45
    sales_window_days: int = 180
    limit: int = 50
    supplier_query: str | None = None

    def tool_arguments(self) -> dict[str, int | str]:
        arguments: dict[str, int | str] = {
            "target_cover_days": self.target_cover_days,
            "sales_window_days": self.sales_window_days,
            "limit": self.limit,
        }
        if self.supplier_query:
            arguments["supplier_query"] = self.supplier_query
        return arguments


def _supplier_query(text: str) -> str | None:
    generic_prefixes = ("todos", "toda", "cada", "mis ", "sus ", "los ", "las ", "el ", "la ")
    generic_terms = {
        "que", "los", "las", "el", "la", "un", "una", "unos", "unas", "mis", "sus",
        "por proveedor", "proveedor", "proveedores", "a proveedor",
        "todos", "todos mis proveedores", "todos los proveedores", "todos mis provedores",
        "mis proveedores", "mis provedores", "cada proveedor", "cada provedor",
    }
    for pattern in SUPPLIER_HINT_PATTERNS:
        match = pattern.search(text)
        if match:
            supplier = " ".join(match.group(1).split()).strip(" :-")
            s_lower = supplier.lower()
            if not supplier or s_lower in generic_terms:
                continue
            if s_lower.startswith(generic_prefixes) and any(
                term in s_lower for term in ("proveedor", "provedor", "proveedores", "provedores")
            ):
                continue
            return supplier[:100]
    return None


def parse_replenishment_request(message: str) -> ReplenishmentRequest | None:
    text = unicodedata.normalize("NFKD", message).encode("ascii", "ignore").decode("ascii").lower()
    no_stock = re.search(
        r"\b(?:sin\s+stock|no\s+(?:tengo|tenemos|hay|queda)\s+(?:nada\s+)?(?:(?:de|en)\s+)?stock|"
        r"stock\s+(?:cero|0|agotado)|agotad[oa]s?|acabad[oa]s?)\b",
        text,
    )
    action = re.search(
        r"\b(?:reponer|reabastecer|enlistar|siguiente\s+compra|proxima\s+compra|"
        r"deberia\s+comprar|debo\s+comprar|comprar|cuales\s+(?:son|hay)?|que\s+productos|mostrar|mostrame|listar|dame)\b",
        text,
    )
    # "productos para reponer" ya es el pedido completo, sin "sin stock".
    standalone = re.search(
        r"\b(?:productos?\s+(?:para|a|por)\s+reponer|que\s+(?:debo|deberia|hay\s+que)\s+reponer)\b",
        text,
    )
    # «Voy a hacer una compra a X, ¿qué productos debería comprar?»: la pregunta
    # real más repetida; en producción el modelo la resolvía con 5+ tools.
    planned_order = re.search(
        r"\b(?:voy|vamos)\s+(?:a\s+)?(?:hacer|realizar)\s+(?:una\s+|un\s+)?(?:compra|pedido)\b",
        text,
    ) and re.search(
        r"\b(?:que|cuales)\s+(?:productos?\s+)?(?:\w+\s+){0,3}?"
        r"(?:deberia|debo|debemos|deberiamos|conviene|recomiendas?|me\s+recomiendas?)\b"
        r"|\bsegun\s+(?:el\s+)?(?:stock|movimiento|rotacion)",
        text,
    )
    if standalone is None and not planned_order and (no_stock is None or action is None):
        return None
    target = re.search(r"\b(\d{1,3})\s+dias?\s+(?:de\s+)?cobertura\b", text)
    window = re.search(r"\b(?:ultimos?|ultimas?)\s+(\d{1,3})\s+dias?\b", text)
    return ReplenishmentRequest(
        target_cover_days=int(target.group(1)) if target else 45,
        sales_window_days=int(window.group(1)) if window else 180,
        supplier_query=_supplier_query(text),
    )

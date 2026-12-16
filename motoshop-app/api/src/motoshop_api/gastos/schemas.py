"""Schemas Pydantic para gastos operativos."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator


CATEGORIAS_VALIDAS = {
    "arriendo",
    "nomina",
    "servicios",
    "mantenimiento",
    "marketing",
    "impuestos",
    "combustible",
    "transporte",
    "papeleria",
    "seguros",
    "otros",
}


class GastoBase(BaseModel):
    mes: str = Field(..., description="YYYY-MM")
    categoria: str = Field(..., description="Una de las categorías predefinidas")
    monto: float = Field(..., ge=0)
    descripcion: str | None = None

    @field_validator("mes")
    @classmethod
    def validar_mes(cls, v: str) -> str:
        if not re.match(r"^\d{4}-\d{2}$", v):
            raise ValueError("mes debe tener formato YYYY-MM")
        return v

    @field_validator("categoria")
    @classmethod
    def validar_categoria(cls, v: str) -> str:
        v_lower = v.lower().strip()
        if v_lower not in CATEGORIAS_VALIDAS:
            raise ValueError(
                f"categoria inválida. Válidas: {', '.join(sorted(CATEGORIAS_VALIDAS))}"
            )
        return v_lower


class GastoCreate(GastoBase):
    """Payload para crear un gasto."""


class GastoUpdate(BaseModel):
    """Payload para actualizar un gasto. Todos los campos opcionales."""

    mes: str | None = None
    categoria: str | None = None
    monto: float | None = Field(default=None, ge=0)
    descripcion: str | None = None

    @field_validator("mes")
    @classmethod
    def validar_mes(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not re.match(r"^\d{4}-\d{2}$", v):
            raise ValueError("mes debe tener formato YYYY-MM")
        return v

    @field_validator("categoria")
    @classmethod
    def validar_categoria(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v_lower = v.lower().strip()
        if v_lower not in CATEGORIAS_VALIDAS:
            raise ValueError(
                f"categoria inválida. Válidas: {', '.join(sorted(CATEGORIAS_VALIDAS))}"
            )
        return v_lower


class CopiarGastosRequest(BaseModel):
    """Copia gastos de un mes a otro. Si `ids` viene, sólo copia esos."""

    mes_origen: str = Field(..., description="YYYY-MM")
    mes_destino: str = Field(..., description="YYYY-MM")
    ids: list[int] | None = Field(
        default=None, description="Subconjunto de gastos del mes origen a copiar; None = todos"
    )

    @field_validator("mes_origen", "mes_destino")
    @classmethod
    def validar_mes(cls, v: str) -> str:
        if not re.match(r"^\d{4}-\d{2}$", v):
            raise ValueError("mes debe tener formato YYYY-MM")
        return v


class GastoResponse(GastoBase):
    id: int
    tenant: str
    created_at: str
    updated_at: str
    created_by: str | None = None


class GastosListResponse(BaseModel):
    items: list[GastoResponse]
    total: int


class CategoriasResponse(BaseModel):
    """Catálogo de categorías predefinidas."""
    categorias: list[str]


class ReglaGasto(BaseModel):
    """Regla del negocio para los gastos que salen de SgHermes.

    - ``tipo="cuenta"``: ``clave`` es una cuenta (o su prefijo) del PUC y
      ``valor`` una categoría o ``"no_gasto"``.
    - ``tipo="tercero"``: ``clave`` es el NIT o la cédula del tercero y
      ``valor`` una categoría o ``"no_gasto"``; gana sobre la cuenta para todos
      los egresos de ese tercero.
    - ``tipo="categoria"``: ``clave`` es una categoría y ``valor`` la fuente:
      ``"auto"``, ``"sghermes"`` o ``"manual"``.

    ``valor=None`` borra la regla (vuelve al comportamiento por defecto).
    """

    tipo: str = Field(..., pattern="^(cuenta|tercero|categoria)$")
    clave: str = Field(..., min_length=1, max_length=20)
    valor: str | None = None

    @field_validator("clave")
    @classmethod
    def limpiar_clave(cls, v: str) -> str:
        return v.strip().lower()

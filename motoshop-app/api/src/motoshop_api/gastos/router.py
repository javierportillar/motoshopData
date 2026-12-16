"""Router CRUD para gastos operativos.

Permisos:
  - admin/gerente: crear, editar, eliminar
  - todos los roles autenticados: listar

Multi-tenant: el tenant se infiere del header X-Tenant. Las queries
filtran por tenant tanto en lectura como en escritura.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query

from motoshop_api.auth.deps import get_current_user, require_role
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User
from motoshop_api.gastos.schemas import (
    CATEGORIAS_VALIDAS,
    CategoriasResponse,
    CopiarGastosRequest,
    GastoCreate,
    GastoResponse,
    GastosListResponse,
    GastoUpdate,
    ReglaGasto,
)
from motoshop_api.gastos.supabase_client import (
    copy_gastos,
    create_gasto,
    delete_gasto,
    list_gastos,
    update_gasto,
)

router = APIRouter(prefix="/api/gastos", tags=["gastos"])


@router.get("/categorias", response_model=CategoriasResponse)
def get_categorias(
    _user: User = Depends(get_current_user),
) -> CategoriasResponse:
    """Catálogo de categorías de gastos predefinidas."""
    return CategoriasResponse(categorias=sorted(CATEGORIAS_VALIDAS))


@router.get("/fuentes")
def get_fuentes(
    desde: str | None = Query(default=None, description="YYYY-MM; por defecto 5 meses atrás"),
    hasta: str | None = Query(default=None, description="YYYY-MM; por defecto este mes"),
    _user: User = Depends(get_current_user),
    tenant: str = Depends(get_tenant),
) -> dict:
    """Gastos por mes y categoría: SgHermes, manual y la fuente que usa el balance.

    También lista las cuentas debitadas en los egresos de SgHermes con su
    clasificación (gasto y categoría, no es gasto, o por clasificar) y los
    terceros a los que se les pagó, con su regla si la tienen.
    """
    from motoshop_api.gastos import fuentes

    hasta = hasta or fuentes.mes_actual_menos(0)
    desde = desde or fuentes.mes_actual_menos(5)
    for valor in (desde, hasta):
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", valor):
            raise HTTPException(status_code=422, detail="Los meses van como YYYY-MM")
    meses = fuentes.meses_entre(desde, hasta)
    if not meses:
        raise HTTPException(status_code=422, detail="'desde' no puede ser posterior a 'hasta'")
    if len(meses) > 24:
        raise HTTPException(status_code=422, detail="El rango no puede pasar de 24 meses")

    combinados = fuentes.calcular(tenant, desde, hasta)
    orden = {"por_clasificar": 0, "gasto": 1, "no_gasto": 2}
    cuentas = sorted(
        combinados.sghermes.cuentas.values(),
        key=lambda c: (orden[c.clasificacion.tipo], -c.total),
    )
    terceros = sorted(
        combinados.sghermes.terceros.values(),
        key=lambda t: (-sum(t.por_clasificar_por_mes.values()), -t.total),
    )
    fuentes_guardadas = combinados.reglas.get("categoria", {})
    return {
        "desde": desde,
        "hasta": hasta,
        "fuente_egresos": combinados.fuente_egresos,
        "aviso": " ".join(combinados.avisos) or None,
        "meses": combinados.meses,
        "cuentas": [fuentes.cuenta_a_json(c) for c in cuentas],
        "terceros": [fuentes.tercero_a_json(t) for t in terceros],
        "fuentes_categoria": {
            categoria: fuentes_guardadas.get(categoria, fuentes.FUENTE_POR_DEFECTO)
            for categoria in fuentes.CATEGORIAS
        },
    }


@router.put("/reglas", status_code=204)
def put_regla(
    payload: ReglaGasto,
    user: User = Depends(require_role("admin", "gerente")),
    tenant: str = Depends(get_tenant),
) -> None:
    """Cambia cómo cuenta el balance una cuenta, un tercero o una categoría.

    Solo admin/gerente. ``valor=null`` vuelve al comportamiento por defecto.
    """
    from motoshop_api.gastos.clasificacion import valor_de_regla_valido
    from motoshop_api.gastos.fuentes import FUENTE_POR_DEFECTO, FUENTES_CATEGORIA
    from motoshop_api.gastos.supabase_client import guardar_regla

    valor = payload.valor.strip().lower() if payload.valor else None
    if payload.tipo in ("cuenta", "tercero"):
        if payload.tipo == "cuenta" and not payload.clave.isdigit():
            raise HTTPException(status_code=422, detail="La cuenta va con sus dígitos del PUC")
        if payload.tipo == "tercero" and not re.fullmatch(r"[0-9a-z][0-9a-z.\-]*", payload.clave):
            raise HTTPException(status_code=422, detail="El tercero va con su NIT o cédula")
        if valor is not None and not valor_de_regla_valido(valor):
            validos = ", ".join(sorted(CATEGORIAS_VALIDAS))
            raise HTTPException(
                status_code=422, detail=f"Valor inválido. Válidos: no_gasto, {validos}"
            )
    else:
        if payload.clave not in CATEGORIAS_VALIDAS:
            raise HTTPException(status_code=422, detail="Categoría inválida")
        if valor is not None and valor not in FUENTES_CATEGORIA:
            raise HTTPException(status_code=422, detail="Fuente inválida: auto, sghermes o manual")
        if valor == FUENTE_POR_DEFECTO:
            valor = None
    guardar_regla(tenant, payload.tipo, payload.clave, valor, user.username)
    return None


@router.get("", response_model=GastosListResponse)
def get_gastos(
    mes: str | None = Query(default=None, description="YYYY-MM"),
    categoria: str | None = Query(default=None),
    fecha_inicio: str | None = Query(default=None, description="YYYY-MM-DD"),
    fecha_fin: str | None = Query(default=None, description="YYYY-MM-DD"),
    _user: User = Depends(get_current_user),
    tenant: str = Depends(get_tenant),
) -> GastosListResponse:
    """Lista gastos del tenant con filtros opcionales."""
    items = list_gastos(
        tenant=tenant,
        mes=mes,
        categoria=categoria.lower() if categoria else None,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
    )
    return GastosListResponse(
        items=[GastoResponse(**i) for i in items],
        total=len(items),
    )


@router.post("", response_model=GastoResponse, status_code=201)
def post_gasto(
    payload: GastoCreate,
    user: User = Depends(require_role("admin", "gerente")),
    tenant: str = Depends(get_tenant),
) -> GastoResponse:
    """Crea un gasto operativo. Solo admin/gerente."""
    created = create_gasto(
        tenant=tenant,
        payload=payload.model_dump(),
        created_by=user.username,
    )
    return GastoResponse(**created)


@router.post("/copiar", response_model=GastosListResponse, status_code=201)
def copiar_gastos(
    payload: CopiarGastosRequest,
    user: User = Depends(require_role("admin", "gerente")),
    tenant: str = Depends(get_tenant),
) -> GastosListResponse:
    """Copia los gastos de un mes a otro. Solo admin/gerente.

    Omite duplicados ya presentes en el mes destino. Devuelve los creados.
    """
    if payload.mes_origen == payload.mes_destino:
        raise HTTPException(status_code=400, detail="El mes origen y destino no pueden ser iguales")
    creados = copy_gastos(
        tenant=tenant,
        mes_origen=payload.mes_origen,
        mes_destino=payload.mes_destino,
        created_by=user.username,
        ids=payload.ids,
    )
    return GastosListResponse(
        items=[GastoResponse(**g) for g in creados],
        total=len(creados),
    )


@router.patch("/{gasto_id}", response_model=GastoResponse)
def patch_gasto(
    gasto_id: int,
    payload: GastoUpdate,
    _user: User = Depends(require_role("admin", "gerente")),
    tenant: str = Depends(get_tenant),
) -> GastoResponse:
    """Actualiza un gasto. Solo admin/gerente."""
    if gasto_id <= 0:
        raise HTTPException(status_code=400, detail="id inválido")
    updated = update_gasto(
        tenant=tenant,
        gasto_id=gasto_id,
        payload=payload.model_dump(exclude_unset=True),
    )
    return GastoResponse(**updated)


@router.delete("/{gasto_id}", status_code=204)
def del_gasto(
    gasto_id: int,
    _user: User = Depends(require_role("admin", "gerente")),
    tenant: str = Depends(get_tenant),
) -> None:
    """Elimina un gasto. Solo admin/gerente."""
    if gasto_id <= 0:
        raise HTTPException(status_code=400, detail="id inválido")
    delete_gasto(tenant=tenant, gasto_id=gasto_id)
    return None

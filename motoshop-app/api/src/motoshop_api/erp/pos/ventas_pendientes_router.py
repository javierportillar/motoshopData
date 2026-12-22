"""Ventas cobradas que no llegaron a SgHermes, vistas por el administrador.

En cualquier nodo (la copia está en la nube, ver ``ventas_pendientes.py``):

- ``PUT  /api/pos/ventas-pendientes/mias``: la caja deja la copia de las que
  tiene pendientes y retira las que ya no.
- ``GET  /api/pos/ventas-pendientes``: el admin ve las de todas las cajas.

Sólo en la PC del negocio, que es la que tiene SgHermes:

- ``POST /api/pos/ventas-pendientes/estado``: cuáles ya son factura. Si la
  respuesta de una venta se perdió, la caja la dejó pendiente aunque sí entró.
- ``POST /api/pos/ventas-pendientes/{venta_id}/enviar``: el admin la factura.
"""

from __future__ import annotations

import datetime
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.users import User, cashier_label, get_all_users
from motoshop_api.erp.guards import require_erp_tenant, require_erp_tenant_any_node
from motoshop_api.erp.idempotency import IdempotencyRepo, get_idempotency_repo
from motoshop_api.erp.invoicing.repo import get_invoices_repo
from motoshop_api.erp.masters.repo import get_terceros_repo
from motoshop_api.erp.pos.router import (
    PosSaleCreate,
    registrar_venta_pos,
    usuario_del_negocio,
)
from motoshop_api.erp.pos.ventas_abiertas import (
    AlmacenVentasAbiertas,
    get_almacen_ventas_abiertas,
)
from motoshop_api.erp.pos.ventas_pendientes import (
    AlmacenPendientes,
    ErrorPendientes,
    PendienteNoValida,
    get_almacen_pendientes,
    validar_id,
)
from motoshop_api.tenants import Tenant

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pos/ventas-pendientes", tags=["erp-pos-legacy"])


class PendientesDeMiCaja(BaseModel):
    model_config = ConfigDict(extra="ignore")

    #: Las que esta caja cobró y siguen sin confirmar (la venta completa).
    ventas: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    #: Ids que esta caja había compartido y ya no tiene (enviadas o descartadas).
    retiradas: list[str] = Field(default_factory=list, max_length=200)


class IdsDeVentas(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ids: list[str] = Field(default_factory=list, max_length=200)


def _almacen(
    almacen: AlmacenPendientes | None = Depends(get_almacen_pendientes),
) -> AlmacenPendientes:
    if almacen is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Este servidor no puede compartir las ventas pendientes.",
                "code": "pendientes_sin_nube",
                "retryable": True,
            },
        )
    return almacen


def _error_nube(exc: ErrorPendientes) -> HTTPException:
    logger.warning("ventas_pendientes: la nube no respondió (%s)", exc)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "message": "No se pudieron leer las ventas pendientes de la nube. Reintenta.",
            "code": "pendientes_error",
            "retryable": True,
        },
    )


def _solo_admin(user: User) -> None:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sólo un administrador ve y envía las ventas pendientes de todas las cajas.",
        )


def _solo_en_la_pc() -> None:
    if os.environ.get("RENDER"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "SgHermes está en la PC del negocio; la nube no puede facturar.",
                "code": "pendientes_sin_nodo",
                "retryable": True,
            },
        )


def _usuario_que_vendio(copia: dict[str, Any], tenant_id: str, admin: User) -> User:
    """Quién cobró la venta: la factura sale a su nombre, no al del admin.

    Manda el nombre que quedó en la venta, porque la copia la pudo dejar la
    persona del turno siguiente. Si no es de un solo usuario del negocio, quien
    dejó la copia; y si ya no existe, el admin.
    """
    venta = copia.get("venta") or {}
    nombre = str(venta.get("cajeroSesion") or venta.get("cashier") or "").strip()
    usuarios = get_all_users()
    if nombre:
        iguales = [
            u
            for u in usuarios.values()
            if u.active
            and usuario_del_negocio(u, tenant_id)
            and nombre in (cashier_label(u.username), u.username)
        ]
        if len(iguales) == 1:
            return iguales[0]
    return usuarios.get(str(copia.get("usuario") or "")) or admin


@router.put("/mias")
def guardar_mis_pendientes(
    body: PendientesDeMiCaja,
    tenant: Tenant = Depends(require_erp_tenant_any_node),
    user: User = Depends(get_current_user),
    almacen: AlmacenPendientes = Depends(_almacen),
) -> dict:
    ahora = datetime.datetime.now(tz=datetime.UTC).isoformat(timespec="seconds")
    try:
        for venta in body.ventas:
            venta_id = validar_id(str(venta.get("id") or ""))
            almacen.guardar(
                tenant.id,
                venta_id,
                {
                    "venta_id": venta_id,
                    "usuario": user.username,
                    "nombre_usuario": cashier_label(user.username),
                    "reportada_en": ahora,
                    "venta": venta,
                },
            )
        for venta_id in body.retiradas:
            almacen.borrar(tenant.id, venta_id)
    except PendienteNoValida as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ErrorPendientes as exc:
        raise _error_nube(exc) from exc
    return {"guardadas": len(body.ventas), "retiradas": len(body.retiradas)}


@router.get("")
def listar_pendientes(
    tenant: Tenant = Depends(require_erp_tenant_any_node),
    user: User = Depends(get_current_user),
    almacen: AlmacenPendientes = Depends(_almacen),
) -> dict:
    _solo_admin(user)
    try:
        copias = almacen.listar(tenant.id)
    except ErrorPendientes as exc:
        raise _error_nube(exc) from exc
    copias.sort(key=lambda c: str((c.get("venta") or {}).get("createdAt") or ""))
    return {"ventas": copias}


@router.post("/estado", dependencies=[Depends(_solo_en_la_pc)])
def estado_de_ventas(
    body: IdsDeVentas,
    tenant: Tenant = Depends(require_erp_tenant),
    _user: User = Depends(get_current_user),
    idempotencia: IdempotencyRepo = Depends(get_idempotency_repo),
) -> dict:
    """Cuáles de esas ventas ya son factura en SgHermes, con su número."""
    registradas = {}
    for venta_id in dict.fromkeys(body.ids):
        factura = idempotencia.get(venta_id)
        if factura is not None:
            registradas[venta_id] = f"{factura.get('prefven') or ''}{factura.get('numfven') or ''}"
    return {"registradas": registradas}


@router.post("/{venta_id}/enviar", status_code=201, dependencies=[Depends(_solo_en_la_pc)])
def enviar_pendiente(
    venta_id: str,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    almacen: AlmacenPendientes = Depends(_almacen),
    repo: Any = Depends(get_invoices_repo),
    ventas_abiertas: AlmacenVentasAbiertas | None = Depends(get_almacen_ventas_abiertas),
    terceros: Any = Depends(get_terceros_repo),
) -> dict:
    """Factura la venta con la misma clave de la caja: si ya había entrado, o
    la caja la envía a la vez, responde la misma factura y no crea otra."""
    _solo_admin(user)
    try:
        copia = almacen.leer(tenant.id, venta_id)
    except PendienteNoValida as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ErrorPendientes as exc:
        raise _error_nube(exc) from exc
    if copia is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": "Esa venta ya no está pendiente: la enviaron o descartaron en la caja.",
                "code": "pendiente_no_disponible",
            },
        )
    try:
        # offline: es una pendiente, así que la factura lleva la hora en que se cobró.
        venta = PosSaleCreate.model_validate(
            {**(copia.get("venta") or {}), "id": venta_id, "offline": True}
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="La copia de la venta está incompleta; envíala desde la caja donde se cobró.",
        ) from exc
    respuesta = registrar_venta_pos(
        venta,
        venta_id,
        tenant=tenant,
        user=user,
        vendedor=_usuario_que_vendio(copia, tenant.id, user),
        repo=repo,
        ventas_abiertas=ventas_abiertas,
        terceros=terceros,
    )
    try:
        almacen.borrar(tenant.id, venta_id)
    except ErrorPendientes as exc:
        # Ya está facturada: la caja retira la copia al enterarse por /estado.
        logger.warning("ventas_pendientes: no se pudo quitar %s (%s)", venta_id, exc)
    return respuesta

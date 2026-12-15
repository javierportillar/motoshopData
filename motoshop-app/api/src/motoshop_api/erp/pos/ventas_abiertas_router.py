"""Endpoints de las ventas abiertas ("colgadas") de la caja.

- ``PUT  /api/pos/ventas-abiertas/mias``: la caja guarda la foto de sus ventas
  y se entera de las que el admin se llevó.
- ``GET  /api/pos/ventas-abiertas``: el admin ve las de todas las cajeras.
- ``POST /api/pos/ventas-abiertas/{venta_id}/traer``: el admin se lleva una a
  su caja para cobrarla.

Viven sólo en la PC del negocio (ver ``ventas_abiertas.py``); en la nube
responden 503 y la caja sigue con lo que tiene en el navegador.
"""

from __future__ import annotations

import datetime
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.users import User
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.erp.pos.ventas_abiertas import (
    AlmacenVentasAbiertas,
    VentaEnCobro,
    VentaNoDisponible,
    VentaNoValida,
    get_almacen_ventas_abiertas,
)
from motoshop_api.tenants import Tenant

router = APIRouter(prefix="/api/pos/ventas-abiertas", tags=["erp-pos-legacy"])

CODIGO_SIN_NODO = "ventas_abiertas_sin_nodo"


class VentasDeMiCaja(BaseModel):
    model_config = ConfigDict(extra="ignore")

    #: Ventas con productos o cliente (las vacías no se mandan).
    ventas: list[dict[str, Any]] = Field(default_factory=list)
    #: La que la cajera tiene en pantalla.
    activa_id: str | None = None
    #: Ventas con el cobro abierto en esta caja: nadie se las puede llevar.
    en_cobro: list[str] = Field(default_factory=list, max_length=6)
    #: Navegador de la caja: el mismo usuario en dos equipos no se pisa.
    dispositivo: str = ""


class TraerVenta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    #: Navegador del admin que se la lleva.
    dispositivo: str = ""


def _almacen(
    almacen: AlmacenVentasAbiertas | None = Depends(get_almacen_ventas_abiertas),
) -> AlmacenVentasAbiertas:
    if almacen is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": (
                    "Las ventas en espera sólo se comparten con la PC del negocio encendida."
                ),
                "code": CODIGO_SIN_NODO,
            },
        )
    return almacen


def _nombre(user: User) -> str:
    return (user.display_name or "").strip() or user.username


def _solo_admin(user: User) -> None:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sólo un administrador ve y trae ventas de otras cajas.",
        )


def _iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).isoformat(timespec="seconds")


def _error_almacen(exc: sqlite3.Error) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "message": "No se pudieron leer las ventas en espera de la PC.",
            "code": "ventas_abiertas_error",
        },
    )


@router.put("/mias")
def guardar_mis_ventas(
    body: VentasDeMiCaja,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    almacen: AlmacenVentasAbiertas = Depends(_almacen),
) -> dict:
    try:
        tomadas = almacen.sincronizar(
            tenant.id,
            user.username,
            _nombre(user),
            body.ventas,
            body.activa_id,
            en_cobro=body.en_cobro,
            dispositivo=body.dispositivo,
        )
    except VentaNoValida as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise _error_almacen(exc) from exc
    return {
        "tomadas": [
            {
                "venta_id": t["venta_id"],
                "numero": t["numero"],
                "por_nombre": t["por_nombre"],
                "tomada_en": _iso(t["tomada_en"]),
            }
            for t in tomadas
        ]
    }


@router.get("")
def listar_ventas_abiertas(
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    almacen: AlmacenVentasAbiertas = Depends(_almacen),
) -> dict:
    _solo_admin(user)
    try:
        filas = almacen.listar(tenant.id)
    except sqlite3.Error as exc:
        raise _error_almacen(exc) from exc
    return {
        "ventas": [
            {
                "venta_id": f["venta_id"],
                "usuario": f["usuario"],
                "nombre_usuario": f["nombre_usuario"],
                "activa": f["activa"],
                "actualizada_en": _iso(f["actualizada_en"]),
                "en_cobro": f["en_cobro"],
                "venta": f["venta"],
            }
            for f in filas
        ]
    }


@router.post("/{venta_id}/traer")
def traer_venta(
    venta_id: str,
    body: TraerVenta | None = None,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    almacen: AlmacenVentasAbiertas = Depends(_almacen),
) -> dict:
    _solo_admin(user)
    try:
        resultado = almacen.tomar(
            tenant.id,
            venta_id,
            user.username,
            _nombre(user),
            dispositivo=body.dispositivo if body else "",
        )
    except VentaNoValida as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except VentaNoDisponible as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": "Esa venta ya no está en espera: la cobraron o la descartaron.",
                "code": "venta_no_disponible",
            },
        ) from exc
    except VentaEnCobro as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"{exc.args[0]} está cobrando esa venta en este momento.",
                "code": "venta_en_cobro",
            },
        ) from exc
    except sqlite3.Error as exc:
        raise _error_almacen(exc) from exc
    return {
        "venta": resultado["venta"],
        "de_usuario": resultado["de_usuario"],
        "de_nombre": resultado["de_nombre"],
    }

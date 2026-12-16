"""Ajustes por rol: qué ve cada rol en la sección de Ventas.

Hoy hay uno: si Gerencia y los vendedores ven el margen (costo y ganancia).
El admin siempre lo ve. Mientras el admin no guarde otra cosa, Gerencia lo ve y
los vendedores no (``VE_MARGEN_POR_DEFECTO``).

Dónde se guarda: un JSON en un bucket privado de Supabase Storage, para que
Render y las PCs de los negocios lean lo mismo sin crear tablas. Cada proceso
lo guarda en memoria ``CACHE_S`` segundos y en disco (la última copia buena):
si Supabase no responde se sigue aplicando lo último que se configuró, no el
valor por defecto. Si no hay nada guardado no queda copia en disco: así una
copia con los valores por defecto de una versión anterior no le vuelve a
mostrar el margen a los vendedores cuando Supabase no responde.

Cómo se oculta: ``MargenPorRolMiddleware`` pone en ``null`` las cifras de
costo y ganancia de las respuestas de Ventas antes de que salgan del servidor.
El front además esconde esas tarjetas, pero no depende de él para ocultarlas.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from motoshop_api.auth.deps import require_role
from motoshop_api.auth.users import User
from motoshop_api.config import settings

logger = logging.getLogger(__name__)

#: Roles que el admin puede ajustar (el admin siempre ve todo).
ROLES_AJUSTABLES = ("gerente", "vendedor")
#: Quién ve el margen mientras el admin no guarde otra cosa.
VE_MARGEN_POR_DEFECTO: dict[str, bool] = {"gerente": True, "vendedor": False}
#: Cada cuánto un proceso vuelve a leer los ajustes guardados.
CACHE_S = 60.0

BUCKET = "app-config"
OBJETO = "ajustes-roles.json"
_COPIA_LOCAL = Path(__file__).resolve().parents[3] / "out" / "ajustes_roles.json"

#: Endpoints de la sección de Ventas que traen costo o ganancia.
RUTAS_CON_MARGEN = frozenset(
    {
        "/api/metrics/sales-month-detail",
        "/api/metrics/sales-day-detail",
        "/api/metrics/sales-day-invoices",
        "/api/metrics/sales-history-extended",
    }
)
#: Claves con costo, ganancia o margen en esas respuestas (a cualquier nivel).
CLAVES_DE_MARGEN = frozenset(
    {
        "margen_bruto",
        "margen_porcentaje",
        "margen",
        "margen_pct",
        "total_margen",
        "costo_total",
        "costo_unitario",
        "total_costo",
        "ganancia",
        "total_ganancia",
    }
)


class AjustesDeRol(BaseModel):
    model_config = ConfigDict(extra="ignore")

    #: Ve costo, ganancia y margen en la sección de Ventas.
    ve_margen: bool


def _por_defecto(rol: str) -> AjustesDeRol:
    return AjustesDeRol(ve_margen=VE_MARGEN_POR_DEFECTO[rol])


class AjustesRoles(BaseModel):
    model_config = ConfigDict(extra="ignore")

    gerente: AjustesDeRol = Field(default_factory=lambda: _por_defecto("gerente"))
    vendedor: AjustesDeRol = Field(default_factory=lambda: _por_defecto("vendedor"))

    @model_validator(mode="before")
    @classmethod
    def _lo_que_falte_toma_el_valor_por_defecto(cls, datos: Any) -> Any:
        """Un rol o un ajuste que no está guardado toma el valor por defecto de su rol."""
        if not isinstance(datos, dict):
            return datos
        completos = dict(datos)
        for rol, ve_margen in VE_MARGEN_POR_DEFECTO.items():
            ajuste = completos.get(rol)
            if ajuste is None:
                completos[rol] = {"ve_margen": ve_margen}
            elif isinstance(ajuste, dict) and ajuste.get("ve_margen") is None:
                completos[rol] = {**ajuste, "ve_margen": ve_margen}
        return completos

    def ve_margen(self, rol: str | None) -> bool:
        if rol == "admin":
            return True
        # Un rol que no se puede ajustar sigue la regla más estricta de los dos.
        if rol not in ROLES_AJUSTABLES:
            return self.gerente.ve_margen and self.vendedor.ve_margen
        return getattr(self, rol).ve_margen


class ErrorAjustes(Exception):
    """No se pudieron leer o guardar los ajustes en Supabase."""


class AlmacenAjustes(Protocol):
    def leer(self) -> dict[str, Any] | None:
        """Lo guardado, o ``None`` si nunca se guardó nada. Falla con ErrorAjustes."""

    def guardar(self, datos: dict[str, Any]) -> None: ...


class SupabaseAlmacenAjustes:
    """Un JSON en un bucket privado de Supabase Storage (service key)."""

    def __init__(self) -> None:
        self._bucket_listo = False

    def _client(self) -> httpx.Client:
        llave = settings.supabase_service_key
        return httpx.Client(
            base_url=f"{settings.supabase_url.rstrip('/')}/storage/v1",
            headers={"apikey": llave, "Authorization": f"Bearer {llave}"},
            timeout=4.0,
        )

    def leer(self) -> dict[str, Any] | None:
        try:
            with self._client() as client:
                resp = client.get(f"/object/{BUCKET}/{OBJETO}")
        except httpx.HTTPError as exc:
            raise ErrorAjustes(type(exc).__name__) from exc
        # Storage responde 400 "not found" (o 404) si el bucket u objeto no existe.
        if resp.status_code in (400, 404):
            return None
        if resp.status_code != 200:
            raise ErrorAjustes(f"status {resp.status_code}")
        try:
            datos = resp.json()
        except ValueError as exc:
            raise ErrorAjustes("json inválido") from exc
        return datos if isinstance(datos, dict) else None

    def guardar(self, datos: dict[str, Any]) -> None:
        cuerpo = json.dumps(datos).encode("utf-8")
        try:
            with self._client() as client:
                if not self._bucket_listo:
                    resp = client.get(f"/bucket/{BUCKET}")
                    if resp.status_code in (400, 404):
                        resp = client.post(
                            "/bucket", json={"id": BUCKET, "name": BUCKET, "public": False}
                        )
                    if resp.status_code not in (200, 201, 409):
                        raise ErrorAjustes(f"bucket status {resp.status_code}")
                    self._bucket_listo = True
                resp = client.post(
                    f"/object/{BUCKET}/{OBJETO}",
                    content=cuerpo,
                    headers={"Content-Type": "application/json", "x-upsert": "true"},
                )
        except httpx.HTTPError as exc:
            raise ErrorAjustes(type(exc).__name__) from exc
        if resp.status_code not in (200, 201):
            raise ErrorAjustes(f"status {resp.status_code}")


class ServicioAjustesRoles:
    """Ajustes vigentes con caché en memoria y copia local de respaldo."""

    def __init__(
        self,
        almacen: AlmacenAjustes | None,
        copia_local: Path | None = None,
        ttl: float = CACHE_S,
        reloj: Callable[[], float] = time.monotonic,
    ) -> None:
        self._almacen = almacen
        self._copia_local = copia_local
        self._ttl = ttl
        self._reloj = reloj
        self._lock = threading.Lock()
        self._valor: AjustesRoles | None = None
        self._leido_en = 0.0

    def obtener(self) -> AjustesRoles:
        with self._lock:
            if self._valor is not None and self._reloj() - self._leido_en < self._ttl:
                return self._valor
            self._valor = self._leer()
            self._leido_en = self._reloj()
            return self._valor

    def _leer(self) -> AjustesRoles:
        if self._almacen is None:
            return self._valor or AjustesRoles()
        try:
            guardado = self._almacen.leer()
            valor = AjustesRoles.model_validate(guardado or {})
        except Exception as exc:  # noqa: BLE001 — Supabase caído no tumba Ventas
            logger.warning("ajustes_roles: no se pudieron leer (%s)", exc)
            return self._valor or self._copia() or AjustesRoles()
        if guardado is None:
            # Nada guardado: rigen los valores por defecto, que no se copian.
            self._borrar_copia()
        else:
            self._guardar_copia(valor)
        return valor

    def guardar(self, nuevos: AjustesRoles) -> AjustesRoles:
        if self._almacen is None:
            raise ErrorAjustes("Supabase no configurado en este servidor")
        self._almacen.guardar(nuevos.model_dump())
        with self._lock:
            self._valor = nuevos
            self._leido_en = self._reloj()
        self._guardar_copia(nuevos)
        return nuevos

    def _copia(self) -> AjustesRoles | None:
        if self._copia_local is None:
            return None
        try:
            return AjustesRoles.model_validate_json(self._copia_local.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _guardar_copia(self, valor: AjustesRoles) -> None:
        if self._copia_local is None:
            return
        try:
            self._copia_local.parent.mkdir(parents=True, exist_ok=True)
            self._copia_local.write_text(valor.model_dump_json(), "utf-8")
        except OSError as exc:
            logger.warning("ajustes_roles: no se guardó la copia local (%s)", exc)

    def _borrar_copia(self) -> None:
        if self._copia_local is None:
            return
        try:
            self._copia_local.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("ajustes_roles: no se borró la copia local (%s)", exc)


_servicio: ServicioAjustesRoles | None = None
_servicio_lock = threading.Lock()


def get_ajustes_roles() -> ServicioAjustesRoles:
    global _servicio
    with _servicio_lock:
        if _servicio is None:
            con_supabase = (
                settings.env != "test"
                and bool(settings.supabase_url)
                and bool(settings.supabase_service_key)
            )
            _servicio = ServicioAjustesRoles(
                SupabaseAlmacenAjustes() if con_supabase else None,
                _COPIA_LOCAL if con_supabase else None,
            )
        return _servicio


# ─── Ocultar el margen en las respuestas ─────────────────────────


def ocultar_margen(valor: Any) -> Any:
    """La misma respuesta con costo, ganancia y margen en ``null``."""
    if isinstance(valor, dict):
        return {
            clave: None if clave in CLAVES_DE_MARGEN else ocultar_margen(dato)
            for clave, dato in valor.items()
        }
    if isinstance(valor, list):
        return [ocultar_margen(dato) for dato in valor]
    return valor


async def _rol_del_token(scope: Scope) -> str | None:
    """Rol vigente del usuario del token (``None`` sin token válido)."""
    from motoshop_api.auth.jwt import decode_token
    from motoshop_api.users.service import get_user_for_auth

    autorizacion = Headers(scope=scope).get("authorization") or ""
    if not autorizacion.lower().startswith("bearer "):
        return None
    payload = decode_token(autorizacion[7:].strip())
    if not payload or payload.get("type") != "access":
        return None
    user = await get_user_for_auth(payload.get("sub"))
    return user.role if user is not None and user.active else None


class MargenPorRolMiddleware:
    """Quita costo y ganancia de las respuestas de Ventas a quien no los ve.

    Debe ir por dentro de ETagMiddleware: así el ETag sale del cuerpo ya
    recortado y un navegador compartido (admin y vendedor en la misma caja)
    no le revalida al vendedor la copia que el admin vio con margen.
    """

    def __init__(
        self,
        app: ASGIApp,
        servicio: Callable[[], ServicioAjustesRoles] = get_ajustes_roles,
    ) -> None:
        self.app = app
        self._servicio = servicio

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in ("GET", "HEAD")
            or scope["path"] not in RUTAS_CON_MARGEN
        ):
            await self.app(scope, receive, send)
            return
        rol = await _rol_del_token(scope)
        # Sin token el endpoint mismo responde 401.
        if rol is None:
            await self.app(scope, receive, send)
            return
        ajustes = await asyncio.to_thread(self._servicio().obtener)
        if ajustes.ve_margen(rol):
            await self.app(scope, receive, send)
            return

        inicio: Message | None = None
        partes: list[bytes] = []

        async def enviar(message: Message) -> None:
            nonlocal inicio
            if message["type"] == "http.response.start":
                inicio = message
                return
            if message["type"] != "http.response.body" or inicio is None:
                await send(message)
                return
            partes.append(message.get("body", b""))
            if message.get("more_body", False):
                return
            cuerpo = b"".join(partes)
            cabeceras = MutableHeaders(scope=inicio)
            if inicio["status"] == 200 and "json" in cabeceras.get("content-type", ""):
                try:
                    recortado = ocultar_margen(json.loads(cuerpo))
                except ValueError:
                    recortado = None
                if recortado is not None:
                    cuerpo = json.dumps(
                        recortado, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    cabeceras["content-length"] = str(len(cuerpo))
            await send(inicio)
            await send({"type": "http.response.body", "body": cuerpo, "more_body": False})

        await self.app(scope, receive, enviar)


# ─── Endpoints (sólo admin) ─────────────────────────────────────

router = APIRouter(prefix="/api/admin/ajustes-roles", tags=["admin-users"])


@router.get("", response_model=AjustesRoles)
async def leer_ajustes_roles(_admin: User = Depends(require_role("admin"))) -> AjustesRoles:
    return await asyncio.to_thread(get_ajustes_roles().obtener)


@router.put("", response_model=AjustesRoles)
async def guardar_ajustes_roles(
    nuevos: AjustesRoles,
    _admin: User = Depends(require_role("admin")),
) -> AjustesRoles:
    try:
        return await asyncio.to_thread(get_ajustes_roles().guardar, nuevos)
    except ErrorAjustes as exc:
        logger.warning("ajustes_roles: no se guardaron (%s)", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No se pudo guardar el ajuste. Reintenta en unos segundos.",
        ) from exc

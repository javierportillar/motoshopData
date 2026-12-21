"""Copia en la nube de las ventas cobradas que no llegaron a SgHermes.

Cuando la PC del negocio no confirma una venta, la caja la guarda en su
navegador ("Ventas pendientes de envío"). El 2026-12-21 cinco ventas de
MasVital quedaron así y el administrador no las veía desde su equipo: no
salían de la caja donde se cobraron. Ahora la caja también deja una copia
aquí, para que el administrador las vea y las envíe desde cualquier PC.

Va en la nube y no en la PC del negocio porque una venta queda pendiente justo
cuando esa PC no responde. Un JSON por venta en un bucket privado de Supabase
Storage (como las fotos de comprobantes y los ajustes por rol), sin tablas
nuevas: ``{tenant}/{venta_id}.json``. Con un archivo por venta, dos cajas (o la
caja y el administrador) nunca pisan la venta de la otra.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

import httpx

from motoshop_api.config import settings

logger = logging.getLogger(__name__)

BUCKET = "pos-ventas-pendientes"
#: Una venta grande (100 líneas) ocupa unos 60 KB.
MAX_BYTES_VENTA = 300_000
#: Copias que se leen de una vez; en la práctica son menos de diez.
MAX_LISTADAS = 200

_RE_TENANT = re.compile(r"^[a-z0-9_-]{1,40}$")
_RE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class PendienteNoValida(ValueError):
    """La venta o su id no se pueden guardar."""


class ErrorPendientes(Exception):
    """No se pudo leer o guardar en la nube."""


def validar_id(venta_id: str) -> str:
    valor = str(venta_id or "").strip()
    if not _RE_ID.match(valor):
        raise PendienteNoValida("Identificador de venta inválido.")
    return valor


def _ruta(tenant: str, venta_id: str) -> str:
    if not _RE_TENANT.match(tenant or ""):
        raise PendienteNoValida("Negocio inválido.")
    return f"{tenant}/{validar_id(venta_id)}.json"


def _cuerpo(copia: dict[str, Any]) -> bytes:
    cuerpo = json.dumps(copia, ensure_ascii=False).encode("utf-8")
    if len(cuerpo) > MAX_BYTES_VENTA:
        raise PendienteNoValida("La venta es demasiado grande para compartirla.")
    return cuerpo


class AlmacenPendientes(Protocol):
    def guardar(self, tenant: str, venta_id: str, copia: dict[str, Any]) -> None: ...

    def borrar(self, tenant: str, venta_id: str) -> None:
        """Quita la copia. Que ya no exista no es un error."""

    def leer(self, tenant: str, venta_id: str) -> dict[str, Any] | None: ...

    def listar(self, tenant: str) -> list[dict[str, Any]]: ...


class AlmacenPendientesMemoria:
    """El mismo contrato en memoria, para las pruebas."""

    def __init__(self) -> None:
        self.objetos: dict[str, bytes] = {}

    def guardar(self, tenant: str, venta_id: str, copia: dict[str, Any]) -> None:
        self.objetos[_ruta(tenant, venta_id)] = _cuerpo(copia)

    def borrar(self, tenant: str, venta_id: str) -> None:
        self.objetos.pop(_ruta(tenant, venta_id), None)

    def leer(self, tenant: str, venta_id: str) -> dict[str, Any] | None:
        cuerpo = self.objetos.get(_ruta(tenant, venta_id))
        return json.loads(cuerpo) if cuerpo is not None else None

    def listar(self, tenant: str) -> list[dict[str, Any]]:
        return [
            json.loads(cuerpo)
            for ruta, cuerpo in self.objetos.items()
            if ruta.startswith(f"{tenant}/")
        ]


class SupabaseAlmacenPendientes:
    """Un JSON por venta en un bucket privado de Supabase Storage (service key)."""

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._bucket_listo = False
        self._transport = transport

    def _client(self) -> httpx.Client:
        llave = settings.supabase_service_key
        return httpx.Client(
            base_url=f"{settings.supabase_url.rstrip('/')}/storage/v1",
            headers={"apikey": llave, "Authorization": f"Bearer {llave}"},
            timeout=5.0,
            transport=self._transport,
        )

    def _asegurar_bucket(self, client: httpx.Client) -> None:
        if self._bucket_listo:
            return
        resp = client.get(f"/bucket/{BUCKET}")
        if resp.status_code in (400, 404):
            resp = client.post("/bucket", json={"id": BUCKET, "name": BUCKET, "public": False})
        if resp.status_code not in (200, 201, 409):
            raise ErrorPendientes(f"bucket status {resp.status_code}")
        self._bucket_listo = True

    def guardar(self, tenant: str, venta_id: str, copia: dict[str, Any]) -> None:
        ruta, cuerpo = _ruta(tenant, venta_id), _cuerpo(copia)
        try:
            with self._client() as client:
                self._asegurar_bucket(client)
                resp = client.post(
                    f"/object/{BUCKET}/{ruta}",
                    content=cuerpo,
                    headers={
                        "Content-Type": "application/json",
                        "Cache-Control": "no-cache",
                        "x-upsert": "true",
                    },
                )
        except httpx.HTTPError as exc:
            raise ErrorPendientes(type(exc).__name__) from exc
        if resp.status_code not in (200, 201):
            raise ErrorPendientes(f"guardar status {resp.status_code}")

    def borrar(self, tenant: str, venta_id: str) -> None:
        ruta = _ruta(tenant, venta_id)
        try:
            with self._client() as client:
                resp = client.request("DELETE", f"/object/{BUCKET}", json={"prefixes": [ruta]})
        except httpx.HTTPError as exc:
            raise ErrorPendientes(type(exc).__name__) from exc
        # 400/404: el bucket o la copia ya no existen, que es lo que se quería.
        if resp.status_code not in (200, 204, 400, 404):
            raise ErrorPendientes(f"borrar status {resp.status_code}")

    @staticmethod
    def _objeto(client: httpx.Client, ruta: str) -> dict[str, Any] | None:
        resp = client.get(f"/object/{BUCKET}/{ruta}")
        if resp.status_code in (400, 404):
            return None
        if resp.status_code != 200:
            raise ErrorPendientes(f"leer status {resp.status_code}")
        try:
            datos = resp.json()
        except ValueError:
            logger.warning("ventas_pendientes: copia ilegible %s", ruta)
            return None
        return datos if isinstance(datos, dict) else None

    def leer(self, tenant: str, venta_id: str) -> dict[str, Any] | None:
        ruta = _ruta(tenant, venta_id)
        try:
            with self._client() as client:
                return self._objeto(client, ruta)
        except httpx.HTTPError as exc:
            raise ErrorPendientes(type(exc).__name__) from exc

    def listar(self, tenant: str) -> list[dict[str, Any]]:
        if not _RE_TENANT.match(tenant or ""):
            raise PendienteNoValida("Negocio inválido.")
        try:
            with self._client() as client:
                resp = client.post(
                    f"/object/list/{BUCKET}",
                    json={"prefix": tenant, "limit": MAX_LISTADAS, "offset": 0},
                )
                # Sin bucket todavía nadie ha dejado una venta pendiente.
                if resp.status_code in (400, 404):
                    return []
                if resp.status_code != 200:
                    raise ErrorPendientes(f"listar status {resp.status_code}")
                rutas = [
                    f"{tenant}/{entrada['name']}"
                    for entrada in resp.json() or []
                    if isinstance(entrada, dict)
                    and entrada.get("id")
                    and str(entrada.get("name") or "").endswith(".json")
                ]
                if not rutas:
                    return []
                with ThreadPoolExecutor(max_workers=min(6, len(rutas))) as hilos:
                    copias = list(hilos.map(lambda ruta: self._objeto(client, ruta), rutas))
        except (httpx.HTTPError, ValueError) as exc:
            raise ErrorPendientes(type(exc).__name__) from exc
        return [copia for copia in copias if copia is not None]


_almacen: SupabaseAlmacenPendientes | None = None
_almacen_lock = threading.Lock()


def get_almacen_pendientes() -> AlmacenPendientes | None:
    """El almacén en la nube; ``None`` en las pruebas o sin Supabase configurado."""
    if settings.env == "test" or not settings.supabase_url or not settings.supabase_service_key:
        return None
    global _almacen
    with _almacen_lock:
        if _almacen is None:
            _almacen = SupabaseAlmacenPendientes()
        return _almacen

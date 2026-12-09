"""Fotos opcionales de comprobantes de transferencia POS en Supabase Storage.

Guarda la foto en un bucket privado de Supabase Storage (`pos-comprobantes`)
usando la service-role key, de modo que funcione desde cualquier nodo local
(MotoShop / MasVital) o Render y pueda verse desde cualquier dispositivo sin
depender de una tabla SQL adicional ni de disco local de un solo PC.

Ruta del objeto: ``{tenant}/{fecha}/{cod_clase}__{num_documento}.{ext}``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from motoshop_api.config import settings

logger = logging.getLogger(__name__)

BUCKET = "pos-comprobantes"
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB

CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
EXT_TO_CONTENT_TYPE: dict[str, str] = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

_RE_TENANT = re.compile(r"^[a-z0-9_-]{1,40}$")
_RE_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_bucket_ensured = False


class ComprobanteFotoError(Exception):
    """Error de validación o almacenamiento al leer/guardar la foto."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ComprobantesFotoRepo(Protocol):
    def subir(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
        contenido: bytes,
        content_type: str,
    ) -> dict[str, Any]: ...

    def listar(self, *, tenant: str, fecha: str) -> list[dict[str, str]]: ...

    def obtener(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
    ) -> tuple[bytes, str] | None: ...


def _validar_segmentos(
    tenant: str, fecha: str, cod_clase: str, num_documento: str | None = None
) -> tuple[str, str, str, str]:
    t = str(tenant or "").strip().lower()
    f = str(fecha or "").strip()
    c = str(cod_clase or "").strip()
    n = str(num_documento or "").strip()
    if not _RE_TENANT.match(t):
        raise ComprobanteFotoError("Tenant inválido para comprobante.", 400)
    if not _RE_FECHA.match(f):
        raise ComprobanteFotoError("Fecha inválida (esperado YYYY-MM-DD).", 400)
    if cod_clase and not _RE_TOKEN.match(c):
        raise ComprobanteFotoError("Clase de documento inválida.", 400)
    if num_documento is not None and not _RE_TOKEN.match(n):
        raise ComprobanteFotoError("Número de documento inválido.", 400)
    return t, f, c, n


def _validar_imagen(contenido: bytes, content_type: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    ext = CONTENT_TYPE_TO_EXT.get(ct)
    if ext is None:
        raise ComprobanteFotoError(
            "Formato de imagen no soportado. Usa JPG, PNG o WebP.", 415
        )
    if not contenido:
        raise ComprobanteFotoError("La imagen está vacía.", 400)
    if len(contenido) > MAX_IMAGE_BYTES:
        raise ComprobanteFotoError(
            "La imagen supera el máximo permitido (5 MB).", 413
        )
    return ext


@dataclass
class FakeComprobantesFotoRepo:
    """Repositorio en memoria para tests unitarios sin red."""

    objetos: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    def subir(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
        contenido: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        t, f, c, n = _validar_segmentos(tenant, fecha, cod_clase, num_documento)
        ext = _validar_imagen(contenido, content_type)
        ct_clean = EXT_TO_CONTENT_TYPE[ext]
        prefix = f"{t}/{f}/{c}__{n}."
        for k in [key for key in self.objetos if key.startswith(prefix)]:
            del self.objetos[k]
        path = f"{prefix}{ext}"
        self.objetos[path] = (contenido, ct_clean)
        return {
            "ok": True,
            "cod_clase": c,
            "num_documento": n,
            "fecha": f,
            "content_type": ct_clean,
        }

    def listar(self, *, tenant: str, fecha: str) -> list[dict[str, str]]:
        t = str(tenant or "").strip().lower()
        f = str(fecha or "").strip()
        if not _RE_TENANT.match(t) or not _RE_FECHA.match(f):
            raise ComprobanteFotoError("Parámetros inválidos.", 400)
        prefix = f"{t}/{f}/"
        items: list[dict[str, str]] = []
        for path in sorted(self.objetos):
            if not path.startswith(prefix):
                continue
            name = path[len(prefix) :]
            stem = name.rsplit(".", 1)[0]
            if "__" not in stem:
                continue
            cod_clase, num_documento = stem.split("__", 1)
            items.append(
                {
                    "cod_clase": cod_clase,
                    "num_documento": num_documento,
                    "fecha": f,
                }
            )
        return items

    def obtener(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
    ) -> tuple[bytes, str] | None:
        t, f, c, n = _validar_segmentos(tenant, fecha, cod_clase, num_documento)
        for ext in ("jpg", "png", "webp"):
            hit = self.objetos.get(f"{t}/{f}/{c}__{n}.{ext}")
            if hit is not None:
                return hit
        return None


class SupabaseComprobantesFotoRepo:
    """Almacenamiento en bucket privado de Supabase Storage."""

    def _headers(self) -> dict[str, str]:
        return {
            "apikey": settings.supabase_service_key,
            "Authorization": f"Bearer {settings.supabase_service_key}",
        }

    def _client(self) -> httpx.Client:
        if not settings.supabase_url or not settings.supabase_service_key:
            raise ComprobanteFotoError(
                "Almacenamiento de comprobantes no configurado en este nodo.",
                503,
            )
        return httpx.Client(
            base_url=f"{settings.supabase_url.rstrip('/')}/storage/v1",
            headers=self._headers(),
            timeout=15.0,
        )

    def _ensure_bucket(self, client: httpx.Client) -> None:
        global _bucket_ensured
        if _bucket_ensured:
            return
        resp = client.get(f"/bucket/{BUCKET}")
        if resp.status_code == 200:
            _bucket_ensured = True
            return
        if resp.status_code in (400, 404):
            create_resp = client.post(
                "/bucket",
                json={"id": BUCKET, "name": BUCKET, "public": False},
            )
            if create_resp.status_code in (200, 201, 409):
                _bucket_ensured = True
                return
            logger.warning(
                "No se pudo crear bucket %s: status=%s", BUCKET, create_resp.status_code
            )
            raise ComprobanteFotoError(
                "No se pudo preparar el almacenamiento de comprobantes.", 502
            )
        raise ComprobanteFotoError(
            "No se pudo verificar el almacenamiento de comprobantes.", 502
        )

    def subir(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
        contenido: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        t, f, c, n = _validar_segmentos(tenant, fecha, cod_clase, num_documento)
        ext = _validar_imagen(contenido, content_type)
        ct_clean = EXT_TO_CONTENT_TYPE[ext]
        object_path = f"{t}/{f}/{c}__{n}.{ext}"
        try:
            with self._client() as client:
                self._ensure_bucket(client)
                resp = client.post(
                    f"/object/{BUCKET}/{object_path}",
                    content=contenido,
                    headers={
                        "Content-Type": ct_clean,
                        "x-upsert": "true",
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("Error HTTP subiendo foto comprobante (%s)", type(exc).__name__)
            raise ComprobanteFotoError(
                "Error de conexión guardando la foto.", 502
            ) from exc

        if resp.status_code >= 400:
            logger.warning(
                "Supabase Storage rechazó subida status=%s path=%s",
                resp.status_code,
                object_path,
            )
            raise ComprobanteFotoError(
                f"No se pudo guardar la foto ({resp.status_code}).", 502
            )
        return {
            "ok": True,
            "cod_clase": c,
            "num_documento": n,
            "fecha": f,
            "content_type": ct_clean,
        }

    def listar(self, *, tenant: str, fecha: str) -> list[dict[str, str]]:
        t = str(tenant or "").strip().lower()
        f = str(fecha or "").strip()
        if not _RE_TENANT.match(t) or not _RE_FECHA.match(f):
            raise ComprobanteFotoError("Parámetros inválidos.", 400)
        if not settings.supabase_url or not settings.supabase_service_key:
            return []
        prefix = f"{t}/{f}"
        try:
            with self._client() as client:
                resp = client.post(
                    f"/object/list/{BUCKET}",
                    json={"prefix": prefix, "limit": 500, "offset": 0},
                )
        except httpx.HTTPError as exc:
            logger.warning("Error HTTP listando fotos comprobante (%s)", type(exc).__name__)
            return []

        if resp.status_code in (400, 404):
            return []
        if resp.status_code >= 400:
            logger.warning("Error listando fotos comprobante status=%s", resp.status_code)
            return []

        try:
            entries = resp.json() or []
        except ValueError:
            return []

        fotos: list[dict[str, str]] = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            name = str(entry.get("name") or "")
            stem = name.rsplit(".", 1)[0]
            if "__" not in stem:
                continue
            cod_clase, num_documento = stem.split("__", 1)
            if _RE_TOKEN.match(cod_clase) and _RE_TOKEN.match(num_documento):
                fotos.append(
                    {
                        "cod_clase": cod_clase,
                        "num_documento": num_documento,
                        "fecha": f,
                    }
                )
        return fotos

    def obtener(
        self,
        *,
        tenant: str,
        fecha: str,
        cod_clase: str,
        num_documento: str,
    ) -> tuple[bytes, str] | None:
        t, f, c, n = _validar_segmentos(tenant, fecha, cod_clase, num_documento)
        try:
            with self._client() as client:
                for ext in ("jpg", "png", "webp"):
                    resp = client.get(f"/object/{BUCKET}/{t}/{f}/{c}__{n}.{ext}")
                    if resp.status_code == 200:
                        ct = (
                            resp.headers.get("content-type")
                            or EXT_TO_CONTENT_TYPE[ext]
                        )
                        return resp.content, ct
        except httpx.HTTPError as exc:
            logger.warning("Error HTTP leyendo foto comprobante (%s)", type(exc).__name__)
            raise ComprobanteFotoError(
                "Error de conexión leyendo la foto.", 502
            ) from exc
        return None


def get_comprobantes_foto_repo() -> ComprobantesFotoRepo:
    return SupabaseComprobantesFotoRepo()

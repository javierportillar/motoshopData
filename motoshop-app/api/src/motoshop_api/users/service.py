"""Lógica de usuarios RBAC: catálogo de módulos, sync de cache y mapeo.

Modelo híbrido: los usuarios de users.yaml se cargan al arrancar y siguen
funcionando; los de Supabase se superponen encima (Supabase gana por username).
La caché se sincroniza al arrancar y tras mutaciones; cada autenticación también
revalida el usuario en Supabase con un TTL corto para propagar cambios entre nodos.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from threading import Lock
from time import monotonic

from motoshop_api.auth.users import User, _users_cache, get_all_users, get_user_by_username
from motoshop_api.tenants import get_all_tenants
from motoshop_api.users import supabase_repo

logger = logging.getLogger(__name__)


# Catálogo de permisos asignables desde Administración de usuarios. Incluye
# módulos de navegación y scopes de las rutas ERP; la habilitación del tenant
# sigue siendo un control independiente.
MANAGEABLE_MODULES: list[dict[str, str]] = [
    {"key": "ventas-summary", "label": "Movimientos, compras, proveedores y clientes"},
    {"key": "inventario", "label": "Inventario"},
    {"key": "decisiones", "label": "Decisiones"},
    {"key": "analisis", "label": "Análisis (gastos, balance)"},
    {"key": "forecast", "label": "Proyección"},
    {"key": "abc", "label": "Análisis ABC"},
    {"key": "dormidos", "label": "Productos dormidos"},
    {"key": "alerts", "label": "Alertas"},
    {"key": "acciones", "label": "Acciones"},
    {"key": "cohortes", "label": "Cohortes"},
    {"key": "vendedores", "label": "Vendedores"},
    {"key": "drift", "label": "Drift"},
    {"key": "chat-ia", "label": "Asistente IA"},
    {"key": "expiry-lots", "label": "Vencimientos y lotes"},
    {"key": "pipeline-observability", "label": "Pipeline"},
    {"key": "data-catalog", "label": "Catálogo de datos"},
    {"key": "erp-invoicing", "label": "POS: facturar ventas y buscar productos"},
    {"key": "pos", "label": "POS: consultar ventas y comprobantes"},
    {"key": "erp-cash", "label": "Caja y bancos: movimientos y arqueos"},
    {"key": "erp-masters", "label": "Maestros: consultar productos, proveedores y terceros"},
    {
        "key": "erp-masters-write",
        "label": "Maestros: crear y editar productos y terceros (solo admin/gerente)",
    },
    {"key": "erp-anulaciones", "label": "Anular documentos (solo admin/gerente)"},
]

_VALID_MODULE_KEYS = {m["key"] for m in MANAGEABLE_MODULES}
VALID_ROLES = ("admin", "gerente", "vendedor")

# Cada proceso (Render y cada PC del negocio) mantiene su propia caché de
# usuarios. Una mutación de Supabase solo actualiza el proceso que la recibió;
# revalidamos por usuario para que las demás instancias adopten roles/permisos.
_AUTH_USER_SYNC_TTL_SECONDS = 30
_auth_user_sync_checked_at: dict[str, float] = {}
_auth_user_sync_lock = Lock()


def valid_modules(modules: list[str]) -> list[str]:
    """Filtra a keys de módulo conocidas, preservando el orden del catálogo."""
    requested = set(modules)
    return [m["key"] for m in MANAGEABLE_MODULES if m["key"] in requested]


def validate_modules(modules: list[str]) -> list[str]:
    """Validate module keys instead of silently widening/narrowing permissions."""
    unknown = sorted(set(modules) - _VALID_MODULE_KEYS)
    if unknown:
        raise ValueError(f"módulo(s) inválido(s): {', '.join(unknown)}")
    return valid_modules(modules)


def validate_tenants(tenant_ids: list[str]) -> list[str]:
    """Require at least one configured tenant for every managed user."""
    if not tenant_ids:
        raise ValueError("tenants_allowed debe incluir al menos un tenant")
    known = set(get_all_tenants())
    unknown = sorted(set(tenant_ids) - known)
    if unknown:
        raise ValueError(f"tenant(s) inválido(s): {', '.join(unknown)}")
    # Deduplicate without changing the order selected by the administrator.
    return list(dict.fromkeys(tenant_ids))


_HERMES_NIT_RE = re.compile(r"^[0-9A-Za-z]{3,15}$")


def validate_hermes_nits(nits: dict[str, str]) -> dict[str, str]:
    """Validate the per-tenant SgHermes seller NITs set by an administrator.

    Keys are configured tenants; values are a ``terceros.nitter`` (up to 15
    chars, without the check digit). An empty value removes the link.
    """
    known = set(get_all_tenants())
    unknown = sorted(set(nits) - known)
    if unknown:
        raise ValueError(f"tenant(s) inválido(s) en hermes_nits: {', '.join(unknown)}")
    cleaned: dict[str, str] = {}
    for tenant_id, raw in nits.items():
        value = str(raw or "").strip()
        if not value:
            continue
        if not _HERMES_NIT_RE.match(value):
            raise ValueError(
                f"NIT de SgHermes inválido para {tenant_id}: solo letras y números "
                "(3 a 15), sin puntos ni dígito de verificación"
            )
        cleaned[tenant_id] = value
    return cleaned


def stored_hermes_nits(row: dict) -> dict[str, str]:
    """Read ``app_users.hermes_nits`` tolerating rows from before the column."""
    raw = row.get("hermes_nits")
    if not isinstance(raw, dict):
        return {}
    return {
        str(tenant_id): str(value).strip()
        for tenant_id, value in raw.items()
        if str(value or "").strip()
    }


def row_to_user(row: dict) -> User:
    """Construye un User de dominio desde una fila de app_users."""
    return User(
        username=row["username"],
        display_name=(row.get("display_name") or "").strip(),
        hashed_password=row["hashed_password"],
        email=row.get("email") or "",
        role=row["role"],
        tenants_allowed=list(row.get("tenants_allowed") or []),
        allowed_modules=list(row.get("allowed_modules") or []),
        active=bool(row.get("active", True)),
        source="supabase",
        hermes_nits=stored_hermes_nits(row),
    )


def public_view(row: dict) -> dict:
    """Vista de un usuario sin el hash de contraseña, para respuestas de la API."""
    return {
        "username": row["username"],
        "display_name": (row.get("display_name") or "").strip(),
        "email": row.get("email") or "",
        "role": row["role"],
        "tenants_allowed": list(row.get("tenants_allowed") or []),
        "allowed_modules": list(row.get("allowed_modules") or []),
        "active": bool(row.get("active", True)),
        "hermes_nits": stored_hermes_nits(row),
        "source": "supabase",
        "manageable": True,
        "created_by": row.get("created_by"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def legacy_public_view(user: User) -> dict:
    """Represent a YAML user without pretending it can be edited in Supabase."""
    return {
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role,
        "tenants_allowed": list(user.tenants_allowed),
        "allowed_modules": list(user.allowed_modules or []),
        "active": user.active,
        "hermes_nits": dict(user.hermes_nits),
        "source": "legacy",
        "manageable": False,
        "created_by": None,
        "created_at": None,
        "updated_at": None,
    }


def merge_public_users(rows: list[dict]) -> list[dict]:
    """Merge Supabase-managed rows with non-overridden legacy YAML identities."""
    managed_usernames = {row["username"] for row in rows}
    views = [public_view(row) for row in rows]
    views.extend(
        legacy_public_view(user)
        for username, user in get_all_users().items()
        if username not in managed_usernames and user.source == "legacy"
    )
    return sorted(views, key=lambda item: item["username"].casefold())


def sync_users_from_supabase() -> int:
    """Superpone los usuarios de Supabase en la cache en memoria. Supabase gana.

    Degrada en silencio: si Supabase no está configurado o falla, no toca la
    cache (queda lo cargado de YAML). Se llama al arrancar y tras cada mutación.

    Env var SUPABASE_USERS_OVERRIDE=false desactiva la superposición para
    permitir recovery de credenciales YAML sin perder la capacidad de sync.
    """
    if os.getenv("SUPABASE_USERS_OVERRIDE", "true").lower() == "false":
        return 0
    if not supabase_repo.is_configured():
        return 0
    try:
        rows = supabase_repo.list_users()
    except Exception as exc:  # noqa: BLE001 — degradación deliberada
        logger.warning("sync de usuarios Supabase omitido: %s", exc)
        return 0
    synced_users = 0
    synced_usernames: list[str] = []
    for row in rows:
        uname = row.get("username", "")
        if uname == "_system_config":
            for mod in row.get("allowed_modules") or []:
                if "=" in mod:
                    k, v = mod.split("=", 1)
                    k_upper = k.strip().upper()
                    v_val = v.strip()
                    if v_val and not os.environ.get(k_upper):
                        os.environ[k_upper] = v_val
            continue
        _users_cache[uname] = row_to_user(row)
        synced_usernames.append(uname)
        synced_users += 1
    now = monotonic()
    with _auth_user_sync_lock:
        for username in synced_usernames:
            _auth_user_sync_checked_at[username] = now
    return synced_users


def refresh_auth_user_from_supabase(username: str) -> None:
    """Actualiza en este proceso el usuario gestionado antes de autorizarlo.

    La consulta es por usuario y se limita a una cada 30 s por proceso. Si
    Supabase no está configurado o no responde, se conserva la caché existente
    para mantener el comportamiento de degradación offline.
    """
    username = username.strip()
    if (
        not username
        or os.getenv("SUPABASE_USERS_OVERRIDE", "true").lower() == "false"
        or not supabase_repo.is_configured()
    ):
        return

    now = monotonic()
    with _auth_user_sync_lock:
        last_checked = _auth_user_sync_checked_at.get(username, 0.0)
        if now - last_checked < _AUTH_USER_SYNC_TTL_SECONDS:
            return
        _auth_user_sync_checked_at[username] = now

    try:
        row = supabase_repo.get_user(username)
    except Exception as exc:  # noqa: BLE001 — auth conserva caché ante caída de Supabase
        logger.warning("sync de usuario Supabase omitido: %s", type(exc).__name__)
        return

    if row is not None:
        _users_cache[username] = row_to_user(row)
        return

    cached = _users_cache.get(username)
    if cached is not None and cached.source == "supabase":
        _users_cache.pop(username, None)


async def get_user_for_auth(username: str | None) -> User | None:
    """Resuelve el usuario con una revalidación Supabase acotada por TTL."""
    if not isinstance(username, str) or not username.strip():
        return None
    await asyncio.to_thread(refresh_auth_user_from_supabase, username)
    return get_user_by_username(username.strip())


def count_active_admins() -> int:
    """Cuántos admin activos hay en la cache (para no dejar el sistema sin admin)."""
    return sum(1 for u in _users_cache.values() if u.role == "admin" and u.active)

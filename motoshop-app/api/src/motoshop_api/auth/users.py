"""Carga de usuarios desde users.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class User(BaseModel):
    username: str
    display_name: str = ""
    hashed_password: str
    email: str
    role: str
    tenants_allowed: list[str] = Field(default_factory=list)
    # None = sin restricción de módulos (usuarios YAML heredados y admin). Una lista
    # (incl. vacía) restringe la navegación a esos módulos. Sólo la ponen los
    # usuarios gestionados en Supabase.
    allowed_modules: list[str] | None = None
    # Un usuario inactivo no puede loguear ni pasar get_current_user.
    active: bool = True
    # Only legacy YAML users may keep the historical empty-list = unrestricted
    # tenant behavior. Managed Supabase users are always explicitly scoped.
    source: Literal["legacy", "supabase"] = "legacy"
    # NIT del tercero de SgHermes que vende con este usuario, por negocio
    # ({"masvital": "59312669"}). El POS lo escribe en facventas como vendedor.
    hermes_nits: dict[str, str] = Field(default_factory=dict)

    def hermes_nit(self, tenant: str) -> str:
        """El NIT de SgHermes del usuario en ese negocio, o "" si no tiene."""
        return str(self.hermes_nits.get(tenant) or "").strip()


_users_cache: dict[str, User] = {}


def load_users(path: str | Path) -> dict[str, User]:
    """Carga usuarios desde un archivo YAML y los cachea."""
    global _users_cache
    path = Path(path)
    if not path.exists():
        return {}

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    _users_cache.clear()
    for u in data.get("users", []):
        user = User(**u)
        _users_cache[user.username] = user
    return _users_cache


def get_user_by_username(username: str) -> User | None:
    """Retorna un usuario por nombre de usuario."""
    return _users_cache.get(username)


def get_all_users() -> dict[str, User]:
    """Retorna todos los usuarios cacheados."""
    return _users_cache.copy()


def cashier_label(actor: object) -> str:
    """Nombre visible del cajero para un login guardado (journal, auditoría)."""
    value = str(actor or "").strip() or "Cajero"
    user = get_user_by_username(value)
    if user and user.display_name.strip():
        return user.display_name.strip()
    return value

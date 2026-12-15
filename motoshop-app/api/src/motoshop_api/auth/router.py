"""Router de autenticación: POST /auth/login, POST /auth/refresh."""

from __future__ import annotations

import asyncio

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from slowapi import Limiter
from slowapi.util import get_remote_address

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.hash import verify_password
from motoshop_api.auth.jwt import create_access_token, create_refresh_token, decode_token
from motoshop_api.auth.schemas import LoginRequest, RefreshRequest, TokenPair, UserMeResponse
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User
from motoshop_api.config import settings
from motoshop_api.tenants import get_tenant_config
from motoshop_api.users.ajustes_roles import get_ajustes_roles
from motoshop_api.users.service import get_user_for_auth

router = APIRouter(prefix="/auth", tags=["auth"])

limiter = Limiter(key_func=get_remote_address)

# Hash dummy precomputado para timing-safe login.
# bcrypt verify contra este toma el mismo tiempo que un verify real.
_DUMMY_BCRYPT_HASH = bcrypt.hashpw(b"dummy_password_that_never_matches", bcrypt.gensalt()).decode()


@router.post("/login", response_model=TokenPair)
@limiter.limit("10/minute")
async def login(request: Request, body: LoginRequest) -> TokenPair:
    """Login con username/password. Retorna access + refresh tokens."""
    user = await get_user_for_auth(body.username)

    if user is None:
        # Timing-safe: ejecutar verify contra hash dummy para consumir tiempo
        verify_password(body.password, _DUMMY_BCRYPT_HASH)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales incorrectas",
        )

    if not verify_password(body.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales incorrectas",
        )

    if not user.active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Usuario inactivo. Contactá al administrador.",
        )

    access = create_access_token(
        subject=user.username,
        role=user.role,
        tenants_allowed=user.tenants_allowed,
    )
    refresh = create_refresh_token(subject=user.username)

    return TokenPair(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.jwt_access_ttl_minutes * 60,
    )


@router.post("/refresh", response_model=TokenPair)
@limiter.limit("10/minute")
async def refresh(request: Request, body: RefreshRequest) -> TokenPair:
    """Renueva tokens usando un refresh token válido."""
    payload = decode_token(body.token)
    if payload is None or payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido o vencido",
        )

    username = payload.get("sub")
    user = await get_user_for_auth(username)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no encontrado",
        )

    access = create_access_token(
        subject=user.username,
        role=user.role,
        tenants_allowed=user.tenants_allowed,
    )
    refresh_new = create_refresh_token(subject=user.username)

    return TokenPair(
        access_token=access,
        refresh_token=refresh_new,
        expires_in=settings.jwt_access_ttl_minutes * 60,
    )


@router.get("/me", response_model=UserMeResponse)
async def get_me(
    request: Request,
    user: User = Depends(get_current_user),
    tenant: str = Depends(get_tenant),
) -> UserMeResponse:
    """Retorna información del usuario autenticado, el tenant activo, sus features
    habilitadas y los módulos efectivos que puede ver."""
    config = get_tenant_config(tenant)
    enabled = config.enabled_features if config else []
    # admin o allowed_modules=None → sin restricción: ve todo lo del tenant.
    # Si tiene una lista de módulos → sólo la intersección con lo del tenant.
    if user.role == "admin" or user.allowed_modules is None:
        effective = list(enabled)
    else:
        allowed = set(user.allowed_modules)
        effective = [f for f in enabled if f in allowed]
    return UserMeResponse(
        username=user.username,
        display_name=user.display_name or user.username,
        email=user.email,
        role=user.role,
        tenants_allowed=user.tenants_allowed,
        current_tenant=tenant,
        enabled_features=enabled,
        allowed_modules=user.allowed_modules,
        effective_modules=effective,
        ve_margen=(await asyncio.to_thread(get_ajustes_roles().obtener)).ve_margen(user.role),
    )

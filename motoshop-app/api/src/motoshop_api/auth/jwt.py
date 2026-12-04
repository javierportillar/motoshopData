"""JWT: creación y decodificación de tokens (HS256)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt

from motoshop_api.config import settings


def create_access_token(subject: str, role: str, tenants_allowed: list[str] | None = None) -> str:
    """Crea un access token con expiración corta."""
    expire = datetime.now(UTC) + timedelta(minutes=settings.jwt_access_ttl_minutes)
    payload = {
        "sub": subject,
        "role": role,
        "tenants_allowed": tenants_allowed or [],
        "type": "access",
        "exp": expire,
        "iat": datetime.now(UTC),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(subject: str) -> str:
    """Crea un refresh token con expiración larga."""
    expire = datetime.now(UTC) + timedelta(days=settings.jwt_refresh_ttl_days)
    payload = {
        "sub": subject,
        "type": "refresh",
        "exp": expire,
        "iat": datetime.now(UTC),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict | None:
    """Decodifica un JWT. Retorna el payload o None si es inválido/vencido."""
    try:
        return jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            leeway=timedelta(seconds=60),
        )
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None

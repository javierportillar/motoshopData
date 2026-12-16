"""Configuración de la API cargada desde variables de entorno."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _candidate_env_paths() -> list[Path]:
    root = Path(__file__).resolve().parent.parent.parent.parent.parent
    api_dir = Path(__file__).resolve().parent.parent.parent
    candidates = [
        api_dir / ".env",
        root / ".env",
        Path("C:/Users/MotoShop/Documents/javidevmoto/motoshop-app/api/.env"),
        Path("C:/Users/MotoShop/Documents/javidevmoto/.env"),
        Path("C:/Users/MotoShop/Documents/javidevmoto/motoshopData/motoshop-app/api/.env"),
        Path("C:/Users/MotoShop/Documents/javidevmoto/motoshopData/.env"),
        Path(".env"),
    ]
    seen = set()
    res = []
    for c in candidates:
        try:
            resolved = c.resolve()
            if resolved not in seen and resolved.is_file():
                seen.add(resolved)
                res.append(resolved)
        except Exception:
            pass
    return res


SYNC_KEYS = {
    "OPENCODE_API_KEY",
    "OPENCODE_API_KEY_FALLBACK",
    "HF_API_TOKEN",
    "OPENCODE_BASE_URL",
    "JWT_SECRET",
}

#: Prefijo de las variables que se copian al entorno del proceso. El cargador de
#: la reconciliación bancaria (`load_node_config`) lee `os.environ`, no el objeto
#: `Settings`, así que sin esto la API y los scripts dependerían de que el shell
#: que los lanza haya exportado las `BANK_*` a mano.
SYNC_PREFIX = "BANK_"


def _sync_env_to_os_environ() -> None:
    for path in _candidate_env_paths():
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip().upper()
                        v = v.strip().strip("\"'")
                        sincronizar = k in SYNC_KEYS or k.startswith(SYNC_PREFIX)
                        if sincronizar and v and not os.environ.get(k):
                            os.environ[k] = v
        except Exception:
            pass


_sync_env_to_os_environ()


class Settings(BaseSettings):
    """Configuración tipada de la API. Lee `.env` del root del repo."""

    _env_files = tuple(str(p) for p in _candidate_env_paths())

    model_config = SettingsConfigDict(
        env_file=_env_files if _env_files else ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    env: str = Field(default="dev")

    mysql_host: str = Field(default="localhost")
    mysql_port: int = Field(default=3306)
    mysql_database: str = Field(default="motoshop2024")
    mysql_user: str = Field(default="api_read")
    mysql_password: str = Field(default="")

    mysql_app_writer_user: str = Field(default="app_writer")
    mysql_app_writer_password: str = Field(default="")

    cors_origins: str = Field(default="http://localhost:3000")

    jwt_secret: str = Field(default="")
    jwt_algorithm: str = Field(default="HS256")
    jwt_access_ttl_minutes: int = Field(default=15)
    jwt_refresh_ttl_days: int = Field(default=7)

    users_file_path: str = Field(default="users.yaml")
    tenants_file_path: str = Field(default="tenants.yaml")

    databricks_host: str = Field(default="")
    databricks_token: str = Field(default="")
    databricks_http_path: str = Field(default="")
    databricks_volume_path: str = Field(default="/Volumes/motoshop/bronze/_landing")

    # ─── DuckDB backend (V1.5) ────────────────────────────────────────
    data_backend: str = Field(default="databricks", description="databricks | duckdb")
    # default vacio (2026-06-15): cualquier valor no-vacio se aplica a TODOS los tenants
    # rompiendo el multi-tenant. Vacio fuerza a los callers a usar _make_db_path(tenant).
    # Si necesitas override explicito por dev local, setealo en .env.
    duckdb_path: str = Field(
        default="",
        description=(
            "Path al archivo DuckDB local. Vacio → se usa _make_db_path(tenant) per-request."
        ),
    )

    # ─── Shared Refresh Token (V1.9) ───────────────────────────────────
    refresh_token: str = Field(
        default="", description="Token compartido para refresh automático vía capture script"
    )

    # ─── Supabase (V1.11 — gastos operativos) ──────────────────────────
    supabase_url: str = Field(
        default="", description="URL del proyecto Supabase (https://xxx.supabase.co)"
    )
    supabase_service_key: str = Field(
        default="", description="Service Role Key — bypassa RLS. Guardar como secreto."
    )

    # ─── Agentic RAG ─────────────────────────────────────────────────
    embedding_api_base: str = Field(
        default="", description="Endpoint OpenAI-compatible de embeddings"
    )
    embedding_api_key: str = Field(default="", description="API key del proveedor de embeddings")
    embedding_model: str = Field(default="text-embedding-3-small")
    agent_conversation_backend: str = Field(
        default="auto", description="auto | supabase | sqlite | memory"
    )
    agent_conversation_db_path: str = Field(default="out/agent_chat.sqlite3")

    # Provider OpenAI-compatible used by briefing and chat. Keeping these in
    # Settings makes values from .env available even when they were not exported
    # into the parent shell (common on Raspberry/systemd and local uvicorn).
    go_api_base: str = Field(default="https://opencode.ai/zen/go/v1")
    opencode_api_key: str = Field(default="")
    go_model: str = Field(default="deepseek-v4-flash")
    go_max_tokens: int = Field(default=8000)
    zen_api_base: str = Field(default="https://router.huggingface.co/v1")
    opencode_api_key_fallback: str = Field(default="")
    zen_model: str = Field(default="Qwen/Qwen2.5-72B-Instruct")
    zen_max_tokens: int = Field(default=8000)
    llm_timeout: int = Field(default=60, ge=1, le=120)
    # Asistente v3 (interruptor modelo_analisis): modelo para preguntas de
    # causa, recomendación o compuestas. Vacío = siempre go_model.
    assistant_analysis_model: str = Field(default="")

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, v: str, info) -> str:
        if info.data.get("env") == "prod" and (not v or len(v) < 32):
            raise ValueError("jwt_secret debe tener >= 32 caracteres en env=prod")
        return v

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def database_url(self) -> str:
        return (
            f"mysql+pymysql://{self.mysql_user}:{self.mysql_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
            f"?charset=utf8"
        )

    @property
    def writer_database_url(self) -> str:
        """URL de conexión para el usuario app_writer (escritura a app_*)."""
        return (
            f"mysql+pymysql://{self.mysql_app_writer_user}:{self.mysql_app_writer_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
            f"?charset=utf8"
        )

    @property
    def erp_database_url(self) -> str:
        """URL transaccional del ERP (mismo usuario app_writer, charset latin1).

        ADR-0008-07: la BD legacy es latin1 (MySQL 5.0.45 no tiene utf8); el
        engine transaccional fuerza latin1 para que el texto acentuado haga
        round-trip sin mojibake y los numéricos pasen como Decimal.
        """
        return (
            f"mysql+pymysql://{self.mysql_app_writer_user}:{self.mysql_app_writer_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
            f"?charset=latin1"
        )


settings = Settings()

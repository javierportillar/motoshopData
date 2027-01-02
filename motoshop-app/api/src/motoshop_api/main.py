"""Punto de entrada de la API FastAPI de MotoShop."""

from __future__ import annotations

import json
import os
import re
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import sqlalchemy.exc
import structlog
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from motoshop_api import __version__
from motoshop_api.admin.router import router as admin_router
from motoshop_api.alerts.router import router as alerts_router
from motoshop_api.app_writes.router import router as app_writes_router
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.router import router as auth_router
from motoshop_api.auth.users import load_users
from motoshop_api.config import settings
from motoshop_api.data_catalog.router import catalog_router
from motoshop_api.erp.annulment.router import router as erp_annulment_router
from motoshop_api.erp.bankreconciliation.router import router as erp_bank_router
from motoshop_api.erp.bankreconciliation.node_router import (
    configurar_modo_despacho as configurar_modo_despacho_banco,
)
from motoshop_api.erp.bankreconciliation.node_router import (
    router as bank_node_router,
)
from motoshop_api.erp.bankreconciliation.node_router import start_sweeper as start_bank_sweeper
from motoshop_api.erp.cash.router import router as erp_cash_router
from motoshop_api.erp.dian.router import router as dian_router
from motoshop_api.erp.engine import ErpSaveFailed
from motoshop_api.erp.invoicing.router import router as erp_invoicing_router
from motoshop_api.erp.masters.router import router as erp_masters_router
from motoshop_api.erp.pos.router import router as erp_pos_router
from motoshop_api.erp.pos.ventas_abiertas_router import router as erp_pos_ventas_abiertas_router
from motoshop_api.erp.pos.ventas_pendientes_router import (
    router as erp_pos_ventas_pendientes_router,
)
from motoshop_api.erp.router import router as erp_router
from motoshop_api.expiry.router import router as expiry_router
from motoshop_api.forecast.router import router as forecast_router
from motoshop_api.gastos.router import router as gastos_router
from motoshop_api.health.router import router as health_router
from motoshop_api.llm.contracts import problem_response
from motoshop_api.llm.router import briefing_router
from motoshop_api.llm.router import router as llm_router
from motoshop_api.logging import RequestIDMiddleware, setup_logging
from motoshop_api.metrics.repo_duckdb import DuckDBNotReadyError
from motoshop_api.metrics.router import router as metrics_router
from motoshop_api.middleware.etag import ETagMiddleware
from motoshop_api.pipeline_runs.router import router as pipeline_runs_router
from motoshop_api.products.router import router as products_router
from motoshop_api.purchase_assessments.router import router as purchase_assessments_router
from motoshop_api.purchase_plans.router import router as purchase_plans_router
from motoshop_api.push.router import router as push_router
from motoshop_api.reports.router import router as reports_router
from motoshop_api.sales.router import router as sales_router
from motoshop_api.stock.router import router as stock_router
from motoshop_api.tenants import load_tenants as load_tenants
from motoshop_api.users.ajustes_roles import MargenPorRolMiddleware
from motoshop_api.users.ajustes_roles import router as ajustes_roles_router
from motoshop_api.users.router import router as users_router


def _is_localhost() -> bool:
    """Detecta si la mÃ¡quina actual es localhost."""
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)
        return ip.startswith("127.") or ip == "::1" or hostname in ("localhost", "127.0.0.1")
    except Exception:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: valida ENV guardrail, carga usuarios, asegura embeddings."""
    setup_logging()
    log = structlog.get_logger("motoshop")

    # â”€â”€ ENV guardrail (R16) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    if settings.env == "test":
        allow_test = os.getenv("ALLOW_TEST_ENV_IN_PROD") == "true"
        if not _is_localhost() and not allow_test:
            raise RuntimeError(
                "ENV=test detected on a non-localhost host. "
                "Set ALLOW_TEST_ENV_IN_PROD=true to override (NOT RECOMMENDED)."
            )
    log.info("env_guardrail_ok", env=settings.env)

    # â”€â”€ Cargar usuarios â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    users_path = Path(settings.users_file_path)
    if not users_path.is_absolute():
        users_path = Path(__file__).resolve().parent.parent.parent / users_path
    if users_path.exists():
        users = load_users(users_path)
        log.info("users_loaded", count=len(users))
    else:
        log.warning("users_file_not_found", path=str(users_path))

    # â”€â”€ Superponer usuarios gestionados en Supabase (RBAC) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    # HÃ­brido: los usuarios de YAML siguen funcionando; Supabase gana por username.
    # Degrada en silencio si Supabase no estÃ¡ configurado.
    from motoshop_api.users.service import sync_users_from_supabase
    supa_count = sync_users_from_supabase()
    log.info("supabase_users_synced", count=supa_count)

    # â”€â”€ Cargar tenants â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    tenants_path = Path(settings.tenants_file_path)
    if not tenants_path.is_absolute():
        tenants_path = Path(__file__).resolve().parent.parent.parent / tenants_path
    if tenants_path.exists():
        tenants = load_tenants(tenants_path)
        log.info("tenants_loaded", count=len(tenants))
    else:
        log.warning("tenants_file_not_found", path=str(tenants_path))

    from motoshop_api.purchase_assessments.worker import start_purchase_assessment_worker

    purchase_assessment_worker = start_purchase_assessment_worker()

    yield
    if purchase_assessment_worker is not None:
        purchase_assessment_worker.stop()
    # â”€â”€ Shutdown: cerrar conexiones DuckDB compartidas â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    from motoshop_api.metrics.repo_duckdb import close_all_shared_connections
    close_all_shared_connections()
    log.info("duckdb_shared_connections_closed")
    # â”€â”€ Shutdown: limpiar conexiones pendientes â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    log.info("shutdown")


app = FastAPI(
    title="MotoShop API",
    version=__version__,
    description="API de consulta remota para MotoShop (Track T). Lectura en F1-F4, escritura app_* desde F5.",
    lifespan=lifespan,
)

# Rate limiting
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _assistant_request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID", "unknown")


def _assistant_path(request: Request) -> bool:
    return request.url.path.startswith(("/api/llm/qa/", "/api/llm/chat/", "/api/reports/"))


@app.exception_handler(RequestValidationError)
async def assistant_validation_handler(request: Request, _exc: RequestValidationError):
    if not _assistant_path(request):
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})
    return problem_response(
        422, "https://api.motoshop/errors/validation", "Request validation failed.",
        _assistant_request_id(request),
    )


@app.exception_handler(HTTPException)
async def assistant_http_exception_handler(request: Request, exc: HTTPException):
    if not _assistant_path(request):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
    detail = exc.detail if isinstance(exc.detail, str) else "Request rejected."
    response = problem_response(
        exc.status_code, f"https://api.motoshop/errors/http-{exc.status_code}", detail,
        _assistant_request_id(request),
    )
    if exc.headers:
        response.headers.update(exc.headers)
    return response


@app.exception_handler(ErpSaveFailed)
async def erp_save_failed_handler(request: Request, exc: ErpSaveFailed) -> JSONResponse:
    """ERP document save failed → retryable 503 (never a silent 500).

    The φ3 unit failed: the journal is FAILED, the legacy rows were
    compensated and the caller can safely retry with the same Idempotency-Key
    (design.md, "Errors: … 503(retryable)").
    """
    logger = structlog.get_logger("motoshop")
    logger.warning(
        "erp_save_failed", path=request.url.path, error=str(exc), docnum=exc.docnum
    )
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "5"},
        content={"detail": str(exc), "retryable": exc.retryable},
    )

# â”€â”€ DuckDB re-descargando desde R2 â†’ 503 'loading' (no 500) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Tras cada deploy/reinicio, Render borra el disco efÃ­mero y {tenant}_gold.duckdb
# se re-descarga de R2 (~1 min). Durante esa ventana devolvemos 503 'loading'
# para que el frontend muestre "servidor cargando" y reintente, en vez de crashear.
@app.exception_handler(DuckDBNotReadyError)
async def duckdb_not_ready_handler(request: Request, _exc: DuckDBNotReadyError) -> JSONResponse:
    logger = structlog.get_logger("motoshop")
    logger.warning("duckdb_not_ready", path=str(request.url.path))
    if _assistant_path(request):
        response = problem_response(
            503,
            "https://api.motoshop/errors/dependency-unavailable",
            "Los datos del tenant todavía se están cargando. Reintentá en unos segundos.",
            _assistant_request_id(request),
        )
        response.headers["Retry-After"] = "5"
        return response
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "5"},
        content={
            "detail": "El servidor está terminando de cargar los datos. Reintentá en unos segundos.",
            "status": "loading",
            "retry_after_seconds": 5,
        },
    )


# MySQL: permiso denegado al usuario de la API (tabla o base completa).
_MYSQL_PERMISO_DENEGADO = {1142, 1143, 1044}
_TABLA_DENEGADA = re.compile(r"for table '([^']+)'")


def _tabla_denegada(driver_args: tuple) -> str | None:
    """``INSERT command denied ... for table 'terceros'`` -> ``terceros``.

    El mensaje de MySQL sólo trae el usuario y la tabla: ningún dato del cliente.
    """
    mensaje = next((a for a in driver_args if isinstance(a, str)), "")
    encontrado = _TABLA_DENEGADA.search(mensaje)
    return encontrado.group(1) if encontrado else None


# MySQL operational errors return a diagnostic 503 without exposing SQL data.
@app.exception_handler(sqlalchemy.exc.OperationalError)
async def mysql_offline_handler(
    request: Request, exc: sqlalchemy.exc.OperationalError
) -> JSONResponse:
    """Return a safe diagnostic when a MySQL-backed operation fails."""
    logger = structlog.get_logger("motoshop")
    driver_error = getattr(exc, "orig", None)
    driver_args = getattr(driver_error, "args", ())
    mysql_code = (
        driver_args[0]
        if driver_args and isinstance(driver_args[0], int)
        else None
    )
    tabla = _tabla_denegada(driver_args) if mysql_code in _MYSQL_PERMISO_DENEGADO else None
    logger.error(
        "mysql_operational_error",
        path=str(request.url.path),
        mysql_code=mysql_code,
        mysql_tabla=tabla,
        driver_error_type=(
            type(driver_error).__name__ if driver_error is not None else None
        ),
    )
    if mysql_code in _MYSQL_PERMISO_DENEGADO and not _assistant_path(request):
        # No es una caída: el usuario de MySQL de la API no tiene el permiso.
        # Reintentar no sirve; hay que aplicar el grant en la PC del negocio.
        donde = f" en la tabla «{tabla}»" if tabla else ""
        return JSONResponse(
            status_code=503,
            content={
                "detail": (
                    "La PC del negocio está conectada, pero su MySQL no le da "
                    f"permiso a la aplicación para escribir{donde} (MySQL {mysql_code}). "
                    "Reintentar no lo arregla: la PC aplica los permisos al reiniciar "
                    "la API; si sigue pasando, avisa al administrador."
                ),
                "status": "degraded",
                "error_code": "database_permission_denied",
                "database_error_code": mysql_code,
                "database_table": tabla,
            },
        )
    if _assistant_path(request):
        return problem_response(
            503,
            "https://api.motoshop/errors/dependency-unavailable",
            "La fuente de datos no está disponible temporalmente.",
            _assistant_request_id(request),
        )
    if settings.env == "prod":
        detail = (
            "Funcionalidad no disponible en cloud. "
            "Requiere el sistema operativo encendido. "
            "Predicciones y alertas están disponibles 24/7."
        )
    else:
        code_hint = f" (MySQL {mysql_code})" if mysql_code is not None else ""
        detail = (
            "El nodo respondió, pero falló una operación en la base de datos del ERP"
            f"{code_hint}. El PC puede seguir encendido; confirma el estado de la "
            "factura en SgHermes antes de reintentar."
        )
    return JSONResponse(
        status_code=503,
        content={
            "detail": detail,
            "status": "degraded",
            "error_code": "database_operational_error",
            "database_error_code": mysql_code,
            "available_endpoints": ["/health", "/api/auth/*", "/api/alerts/*", "/api/forecast/*", "/api/metrics/*", "/api/products/*", "/api/purchase-plans/*"],
        },
    )

# Costo y ganancia de Ventas sólo a los roles que los ven. Por dentro de
# ETagMiddleware: el ETag se calcula sobre el cuerpo ya recortado.
app.add_middleware(MargenPorRolMiddleware)

# ETag / Conditional Requests (304 Not Modified)
app.add_middleware(ETagMiddleware)

# GZip Compression (ancho de banda outbound, mÃ­nimo 1000 bytes)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["*"],
)

# Request ID + PII redaction
app.add_middleware(RequestIDMiddleware)

# Routers â€” todos bajo /api (estÃ¡ndar REST)
app.include_router(auth_router, prefix="/api")
module_access = [Depends(require_route_module)]
app.include_router(pipeline_runs_router, prefix="/api", dependencies=module_access)
app.include_router(products_router, prefix="/api", dependencies=module_access)
app.include_router(stock_router, prefix="/api", dependencies=module_access)
app.include_router(sales_router, prefix="/api", dependencies=module_access)
app.include_router(catalog_router, prefix="/api", dependencies=module_access)
app.include_router(health_router, prefix="/api")
app.include_router(briefing_router, prefix="/api")
app.include_router(llm_router, prefix="/api", dependencies=module_access)
app.include_router(metrics_router, prefix="/api", dependencies=module_access)
app.include_router(push_router, prefix="/api", dependencies=module_access)
app.include_router(forecast_router, prefix="/api", dependencies=module_access)
app.include_router(admin_router, prefix="/api")
app.include_router(alerts_router, prefix="/api", dependencies=module_access)
app.include_router(app_writes_router, prefix="/api", dependencies=module_access)
app.include_router(purchase_plans_router, prefix="/api", dependencies=module_access)
app.include_router(purchase_assessments_router, prefix="/api", dependencies=module_access)
app.include_router(gastos_router, dependencies=module_access)  # ya tiene prefix=/api/gastos
app.include_router(expiry_router, prefix="/api", dependencies=module_access)
app.include_router(users_router)  # ya tiene prefix=/api/admin/users
app.include_router(ajustes_roles_router)  # /api/admin/ajustes-roles (sólo admin)
app.include_router(reports_router, prefix="/api")
app.include_router(erp_router, prefix="/api/erp")
app.include_router(erp_masters_router, prefix="/api", dependencies=module_access)
app.include_router(erp_cash_router, prefix="/api", dependencies=module_access)
app.include_router(erp_invoicing_router, prefix="/api", dependencies=module_access)
app.include_router(erp_annulment_router, prefix="/api", dependencies=module_access)
app.include_router(erp_bank_router, prefix="/api", dependencies=module_access)
app.include_router(erp_pos_router, dependencies=module_access)
app.include_router(erp_pos_ventas_abiertas_router, dependencies=module_access)
app.include_router(erp_pos_ventas_pendientes_router, dependencies=module_access)
app.include_router(dian_router, prefix="/api/erp/dian")

# Plano de control del nodo de verificacion bancaria (F0/F1). No lleva
# `module_access` a proposito: el agente se autentica con su token de nodo
# (`X-Node-Token`), no con el JWT del usuario.
app.include_router(bank_node_router, prefix="/api/erp/bank/node")

# `BANK_DISPATCH_MODE=queue` cambia solo el despacho del POST de
# verificaciones (enqueue en vez de hilo en la API). El default `local` no
# toca nada. El barrido rescata jobs `ejecutando` vencidos en los dos modos.
configurar_modo_despacho_banco(app)
start_bank_sweeper()


def _deployed_commit() -> str | None:
    """SHA corto de la versión que corre: el de Render en la nube y, en las PC,
    el que el Guardian confirmó después de dejar sana la API local."""
    if os.environ.get("RENDER"):
        value = os.environ.get("RENDER_GIT_COMMIT", "").strip().lower()
        return value[:8] if re.fullmatch(r"[0-9a-f]{7,40}", value) else None
    repo_root = Path(__file__).resolve().parents[4]
    marker = repo_root / "infra" / "logs" / "deployed_sha.txt"
    try:
        value = marker.read_text(encoding="ascii").strip().lower()
    except (OSError, UnicodeError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{7,40}", value) else None


class PermisosBd(BaseModel):
    """Resultado de `infra/sync_db_grants.py` en el último arranque de la API."""

    #: ok | incompleto | sin_credencial | error | omitido
    estado: str
    #: Tablas donde app_writer todavía no tiene lo que declaran los grants.
    faltan: list[str] = []
    fecha: str | None = None


class Vigilancia(BaseModel):
    """Última vuelta de `infra/vigia_nodo.ps1`, que corre cada 5 minutos en la PC."""

    #: Si es vieja, el vigía dejó de correr.
    fecha: str | None = None
    #: ok | arrancado | descongelado | no_arranca | desactivado | sin_tarea
    guardian: str | None = None
    #: ok | bloqueada | version_con_error | api_no_volvio | sin_datos
    versiones: str | None = None
    #: ok | fallando | reiniciado | no_reinicia | sin_internet | sin_api
    tunel: str | None = None


class HealthResponse(BaseModel):
    status: str
    version: str
    env: str
    deployed_commit: str | None = None
    #: Negocio cuya base SgHermes tiene esta PC (None = no se pudo determinar).
    #: Permite verificar desde afuera que la guarda de nodo reconoce su base.
    node_tenant: str | None = None
    #: Permisos MySQL de app_writer según el último arranque (None = sin dato).
    permisos_bd: PermisosBd | None = None
    #: Quién cuida la PC y si está al día (None = sin vigía instalado o en la nube).
    vigilancia: Vigilancia | None = None
    #: Estado del proveedor del modelo según las llamadas reales desde el
    #: arranque (ok | degradado | caido | sin_datos). Sin secretos.
    llm: dict | None = None


def _permisos_bd() -> PermisosBd | None:
    """Lee el resultado que deja el arranque; nunca rompe el /health."""
    repo_root = Path(__file__).resolve().parents[4]
    ruta = repo_root / "infra" / "logs" / "db_grants.json"
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
        return PermisosBd(
            estado=str(datos.get("estado") or "desconocido"),
            faltan=[str(t) for t in datos.get("faltan") or []],
            fecha=datos.get("fecha"),
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _vigilancia() -> Vigilancia | None:
    """Lee el resultado que deja el vigía; nunca rompe el /health."""
    ruta = Path(__file__).resolve().parents[4] / "infra" / "logs" / "vigia_estado.json"
    try:
        return Vigilancia.model_validate(json.loads(ruta.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return None


def _node_tenant() -> str | None:
    """Negocio de la base MySQL de este proceso; nunca rompe el /health."""
    import os

    if os.environ.get("RENDER"):
        return None  # la nube no tiene SgHermes propio
    try:
        from motoshop_api.erp.guards import tenant_del_nodo

        return tenant_del_nodo()
    except Exception:  # noqa: BLE001 - el health no depende de tenants.yaml
        return None


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    """Endpoint de salud usado por el tÃºnel y el monitoreo."""
    return HealthResponse(
        status="ok",
        version=__version__,
        env=settings.env,
        deployed_commit=_deployed_commit(),
        node_tenant=_node_tenant(),
        permisos_bd=_permisos_bd(),
        vigilancia=_vigilancia(),
        llm=_llm_health(),
    )


def _llm_health() -> dict | None:
    """Nunca rompe el /health ni llama al proveedor."""
    try:
        from motoshop_api.llm.client import provider_health

        return provider_health()
    except Exception:  # noqa: BLE001
        return None


@app.head("/health", tags=["meta"])
def health_head() -> Response:
    """HEAD para monitoreo externo (UptimeRobot, Render health check)."""
    return Response(status_code=200)


@app.get("/demo", response_class=HTMLResponse, tags=["meta"])
def demo():
    """PÃ¡gina de demo interactiva para probar la API desde el celular."""
    html_path = Path(__file__).parent / "demo.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

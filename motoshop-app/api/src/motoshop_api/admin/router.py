"""Router de administración: refresh de datos, health, etc.

POST /api/admin/data/refresh — recarga DuckDB desde R2 sin reiniciar uvicorn.
Requiere rol admin.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from slowapi import Limiter
from slowapi.util import get_remote_address

from motoshop_api.auth.deps import require_module, require_refresh_token_or_admin, require_role
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User
from motoshop_api.config import settings
from motoshop_api.metrics.repo_duckdb import (
    close_all_shared_connections,
    get_shared_connection,
)
from motoshop_api.metrics.router import _clear_metrics_cache

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

limiter = Limiter(key_func=get_remote_address)
_manual_refresh_process: subprocess.Popen | None = None


class RefreshResponse(BaseModel):
    status: str
    detail: str
    path: str
    size_bytes: int
    freshness_utc: str | None = None


class LocalRefreshTriggerResponse(BaseModel):
    status: str
    detail: str
    process_id: int


class LocalRefreshStatusResponse(BaseModel):
    refresh_marker_commit: str | None = None
    auto_pull_lock_exists: bool = False
    auto_pull_lock_age_seconds: float | None = None
    infra_python_exists: bool = False
    api_python_exists: bool = False
    pipeline_run_helper_exists: bool = False
    run_all_script_exists: bool = False
    manual_process_id: int | None = None
    manual_process_running: bool | None = None
    manual_process_exit_code: int | None = None
    auto_pull_log_tail: list[str]
    manual_auto_pull_log_tail: list[str]
    refresh_log_tail: list[str]


def _get_duckdb_path(tenant: str = "motoshop") -> Path:
    from motoshop_api.metrics.repo_duckdb import _make_db_path

    # Ignore global settings.duckdb_path so tenant-scoped refreshes and status
    # checks never overwrite or read another tenant's DuckDB file.
    return _make_db_path(tenant)


def _get_pipeline_runs_db_path(tenant: str = "motoshop") -> Path:
    env_override = os.environ.get("PIPELINE_RUNS_DB_PATH")
    if env_override:
        return Path(env_override)
    suffix = f"{tenant}_pipeline_runs.duckdb"
    return Path(f"/tmp/{suffix}" if os.environ.get("ENV") == "prod" else f"out/{suffix}")


def _safe_log_tail(path: Path, limit: int = 40) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []

    safe_lines = []
    for line in lines:
        line = re.sub(
            r"(?i)(password|token|secret|access[_-]?key|api[_-]?key)(\s*[:=]\s*)[^\s,;]+",
            r"\1\2[REDACTED]",
            line,
        )
        line = re.sub(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", line)
        safe_lines.append(line[:1600])
    return safe_lines


@router.post("/etl/refresh", response_model=LocalRefreshTriggerResponse)
@limiter.limit("1/minute")
async def trigger_local_etl_refresh(
    request: Request,
    _: User = Depends(require_role("admin")),
) -> LocalRefreshTriggerResponse:
    """Inicia el auto-pull local, que valida y ejecuta el refresh pendiente."""
    global _manual_refresh_process

    if os.name != "nt":
        raise HTTPException(status_code=503, detail="La ejecución local del ETL solo está disponible en el nodo Windows.")

    repo_root = Path(__file__).resolve().parents[5]
    script = repo_root / "infra" / "auto_pull_and_apply.ps1"
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not script.is_file() or not powershell:
        raise HTTPException(status_code=503, detail="No se encontró el auto-pull local de MotoShop.")

    if _manual_refresh_process is not None and _manual_refresh_process.poll() is None:
        raise HTTPException(status_code=409, detail="Ya hay un auto-pull manual en ejecución.")

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    manual_log_path = repo_root / "infra" / "logs" / "manual_auto_pull.log"
    manual_log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with manual_log_path.open("a", encoding="utf-8") as output:
            output.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S %z')}] Starting auto-pull process.\n")
            output.flush()
            process = subprocess.Popen(
                [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                cwd=str(repo_root),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                close_fds=True,
            )
            output.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S %z')}] Started PID {process.pid}.\n")
            output.flush()
    except OSError as exc:
        logger.exception("Unable to start local ETL refresh")
        raise HTTPException(status_code=503, detail="No se pudo iniciar el auto-pull local.") from exc

    _manual_refresh_process = process

    return LocalRefreshTriggerResponse(
        status="started",
        detail="Auto-pull iniciado; procesará el ETL pendiente y registrará el resultado en infra/logs.",
        process_id=process.pid,
    )


@router.get("/etl/refresh/status", response_model=LocalRefreshStatusResponse)
@limiter.limit("10/minute")
async def local_etl_refresh_status(
    request: Request,
    _: User = Depends(require_role("admin")),
) -> LocalRefreshStatusResponse:
    """Consulta el progreso y errores recientes del refresh local."""
    if os.name != "nt":
        raise HTTPException(status_code=503, detail="El estado del ETL local solo está disponible en el nodo Windows.")

    repo_root = Path(__file__).resolve().parents[5]
    log_dir = repo_root / "infra" / "logs"
    marker_path = log_dir / "last_data_pipeline_refresh_commit.txt"
    lock_path = repo_root / "infra" / "auto_pull.lock"
    infra_python_exists = (repo_root / ".venv-infra" / "Scripts" / "python.exe").is_file()
    api_python_exists = (repo_root / "motoshop-app" / "api" / ".venv" / "Scripts" / "python.exe").is_file()
    pipeline_run_helper_exists = (repo_root / "scripts" / "pipeline_runs_db.py").is_file()
    run_all_script_exists = (repo_root / "pipeline" / "run_all.py").is_file()
    try:
        marker = marker_path.read_text(encoding="ascii").strip() or None
    except OSError:
        marker = None
    try:
        lock_age = max(0.0, time.time() - lock_path.stat().st_mtime)
        lock_exists = True
    except OSError:
        lock_age = None
        lock_exists = False

    process_id = None
    process_running = None
    process_exit_code = None
    if _manual_refresh_process is not None:
        process_id = _manual_refresh_process.pid
        process_exit_code = _manual_refresh_process.poll()
        process_running = process_exit_code is None

    return LocalRefreshStatusResponse(
        refresh_marker_commit=marker,
        auto_pull_lock_exists=lock_exists,
        auto_pull_lock_age_seconds=lock_age,
        infra_python_exists=infra_python_exists,
        api_python_exists=api_python_exists,
        pipeline_run_helper_exists=pipeline_run_helper_exists,
        run_all_script_exists=run_all_script_exists,
        manual_process_id=process_id,
        manual_process_running=process_running,
        manual_process_exit_code=process_exit_code,
        auto_pull_log_tail=_safe_log_tail(log_dir / "auto_pull.log"),
        manual_auto_pull_log_tail=_safe_log_tail(log_dir / "manual_auto_pull.log"),
        refresh_log_tail=_safe_log_tail(log_dir / "refresh_v15.log"),
    )


def _run_purchase_assessment_refresh(tenant: str, db_path: str) -> None:
    """Run purchase backfill after the response without coupling it to refresh success."""
    try:
        from motoshop_api.purchase_assessments.service import refresh_purchase_assessments

        refresh_purchase_assessments(tenant, db_path)
    except Exception as exc:
        logger.warning(
            "Purchase assessment background task unavailable tenant=%s error_type=%s",
            tenant,
            type(exc).__name__,
        )


@router.post("/data/refresh", response_model=RefreshResponse)
@limiter.limit("3/minute")
async def data_refresh(
    request: Request,
    background_tasks: BackgroundTasks,
    tenant: str = Depends(get_tenant),
    _: bool = Depends(require_refresh_token_or_admin),
) -> RefreshResponse:
    """Recarga el archivo DuckDB desde R2 y limpia el cache de métricas.

    No requiere restart de uvicorn. La próxima request a cualquier endpoint
    de métricas usará los datos frescos.

    Tenant-aware desde 2026-06-16: refresca el DuckDB del tenant activo.
    """
    from motoshop_api.metrics.repo_duckdb import _bootstrap_duckdb_from_r2

    db_path = _get_duckdb_path(tenant)

    r2_endpoint = os.environ.get("R2_ENDPOINT")
    r2_key = os.environ.get("R2_ACCESS_KEY_ID")
    r2_secret = os.environ.get("R2_SECRET_ACCESS_KEY")

    if not all([r2_endpoint, r2_key, r2_secret]):
        raise HTTPException(
            status_code=503,
            detail="R2 credentials not configured. Set R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY.",
        )

    try:
        # Forzar re-download sin borrar el snapshot activo. Si R2 falla o
        # devuelve un archivo inválido, el tenant debe seguir usando la versión
        # anterior hasta que el nuevo snapshot pueda validarse y publicarse.
        refreshed = _bootstrap_duckdb_from_r2(db_path, tenant=tenant, force=True)

        if not refreshed or not db_path.exists():
            raise HTTPException(
                status_code=503,
                detail="Refresh failed: no valid new DuckDB snapshot was published. Check R2 connectivity.",
            )

        # Limpiar cache de métricas para que la próxima request use datos frescos
        _clear_metrics_cache()
        logger.info("Metrics cache cleared after DuckDB refresh")

        # Cerrar conexión DuckDB compartida vieja. Sin esto, la próxima request
        # sigue usando la conexión abierta antes del re-download y devuelve datos
        # stale aunque el archivo en disco ya sea el nuevo.
        close_all_shared_connections()
        # CRITICAL (v1.10.7): el router cachea instancias de DuckDBMetricsRepo por
        # tenant, y cada repo guarda self._con apuntando a la conexión compartida.
        # Si cerramos las conexiones pero dejamos los repos cacheados, todas las
        # queries posteriores fallan con HTTP 500 ("connection closed") hasta
        # reiniciar el proceso. Hay que vaciar el cache de repos también para que
        # la próxima request reconstruya el repo y abra una conexión fresca.
        from motoshop_api.metrics.router import _duckdb_repos
        _duckdb_repos.clear()
        logger.info("Shared DuckDB connections closed and repo cache cleared")

        size_bytes = db_path.stat().st_size
        freshness = None
        try:
            from datetime import UTC, datetime
            mtime = db_path.stat().st_mtime
            freshness = datetime.fromtimestamp(mtime, UTC).isoformat()
        except Exception:
            pass

        background_tasks.add_task(_run_purchase_assessment_refresh, tenant, str(db_path))

        return RefreshResponse(
            status="ok",
            detail="DuckDB refreshed from R2. Metrics cache cleared.",
            path=str(db_path),
            size_bytes=size_bytes,
            freshness_utc=freshness,
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("DuckDB refresh failed")
        raise HTTPException(
            status_code=500,
            detail=f"Refresh failed: {exc}",
        )


@router.post("/pipeline/refresh", response_model=RefreshResponse)
@limiter.limit("3/minute")
async def pipeline_refresh(
    request: Request,
    tenant: str = Depends(get_tenant),
    _: bool = Depends(require_refresh_token_or_admin),
) -> RefreshResponse:
    """Recarga pipeline_runs.duckdb desde R2 sin reiniciar uvicorn.

    Tenant-aware desde 2026-06-16: refresca el pipeline_runs del tenant activo.
    """
    from motoshop_api.pipeline_runs.repo import _bootstrap_pipeline_db_from_r2

    db_path = _get_pipeline_runs_db_path(tenant)

    r2_endpoint = os.environ.get("R2_ENDPOINT")
    r2_key = os.environ.get("R2_ACCESS_KEY_ID")
    r2_secret = os.environ.get("R2_SECRET_ACCESS_KEY")

    if not all([r2_endpoint, r2_key, r2_secret]):
        raise HTTPException(
            status_code=503,
            detail="R2 credentials not configured. Set R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY.",
        )

    try:
        refreshed = _bootstrap_pipeline_db_from_r2(db_path, tenant=tenant, force=True)

        if not refreshed or not db_path.exists():
            raise HTTPException(
                status_code=503,
                detail="Refresh failed: no valid new pipeline snapshot was published. Check R2 connectivity.",
            )

        size_bytes = db_path.stat().st_size
        freshness = None
        try:
            from datetime import UTC, datetime
            mtime = db_path.stat().st_mtime
            freshness = datetime.fromtimestamp(mtime, UTC).isoformat()
        except Exception:
            pass

        return RefreshResponse(
            status="ok",
            detail="Pipeline runs DuckDB refreshed from R2.",
            path=str(db_path),
            size_bytes=size_bytes,
            freshness_utc=freshness,
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Pipeline refresh failed")
        raise HTTPException(
            status_code=500,
            detail=f"Pipeline refresh failed: {exc}",
        )


# ── Data status (V1.8) ──────────────────────────────────────────────────


class DataStatusResponse(BaseModel):
    sales_max_date: str | None = None
    sales_days_lag: int | None = None
    inventory_snapshot_date: str | None = None
    invalid_future_sales_rows: int = 0
    latest_pipeline_run_status: str | None = None
    duckdb_freshness_utc: str | None = None
    duckdb_backend: str = "duckdb"


@router.get(
    "/data/status",
    response_model=DataStatusResponse,
    dependencies=[Depends(require_module("pipeline-observability"))],
)
async def data_status(
    request: Request,
    tenant: str = Depends(get_tenant),
    user: User = Depends(require_role("admin", "gerente")),
) -> DataStatusResponse:
    """Estado real de los datos: fecha máxima, lag, filas inválidas, frescura."""
    from datetime import date, datetime, timezone

    db_path = _get_duckdb_path(tenant)
    con = get_shared_connection(db_path)
    # Max sales date
    max_date = con.execute(
        "SELECT MAX(business_date) FROM gold_mart_ventas_diarias_sku"
    ).fetchone()[0]

    max_date_str = str(max_date) if max_date else None
    days_lag = (date.today() - max_date).days if max_date else None

    # Inventory snapshot
    inv_snapshot = con.execute(
        "SELECT MAX(snapshot_date) FROM gold_mart_inventario_actual"
    ).fetchone()[0]
    inv_snapshot_str = str(inv_snapshot) if inv_snapshot else None

    # Invalid future sales (> tomorrow)
    invalid = con.execute(
        "SELECT COUNT(*) FROM silver_fact_ventas WHERE business_date > CURRENT_DATE + 1"
    ).fetchone()[0]

    # DuckDB freshness
    mtime = db_path.stat().st_mtime
    freshness_utc = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()

    # Latest pipeline run status (tenant-specific)
    last_status: str | None = None
    pipeline_db_path = _get_pipeline_runs_db_path(tenant)
    if pipeline_db_path.exists():
        try:
            p_con = get_shared_connection(pipeline_db_path)
            row = p_con.execute(
                "SELECT status FROM app_pipeline_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            last_status = row[0] if row else None
        except Exception:
            logger.debug("Could not query pipeline_runs DB", exc_info=True)

    return DataStatusResponse(
        sales_max_date=max_date_str,
        sales_days_lag=days_lag,
        inventory_snapshot_date=inv_snapshot_str,
        invalid_future_sales_rows=int(invalid or 0),
        latest_pipeline_run_status=last_status,
        duckdb_freshness_utc=freshness_utc,
    )


# ── LLM cost dashboard ─────────────────────────────────────────────────

class LLMCostItem(BaseModel):
    model: str
    calls: int
    tokens_input: int
    tokens_output: int
    success_rate: float
    cost_usd: float


class LLMCostResponse(BaseModel):
    month: str
    total_calls: int
    total_tokens_input: int
    total_tokens_output: int
    total_cost_usd: float
    per_model: list[LLMCostItem]


@router.get("/llm-cost", response_model=LLMCostResponse)
@limiter.limit("10/minute")
async def llm_cost(
    request: Request,
    user: User = Depends(require_role("admin")),
) -> LLMCostResponse:
    """Dashboard de costos LLM del mes actual. Admin-only.

    Lee la tabla app_llm_usage en MySQL. Si MySQL no está disponible,
    devuelve ceros (el cost logging es best-effort, no bloquea la API).
    """
    from datetime import datetime

    month_str = datetime.now().strftime("%Y-%m")

    try:
        import pymysql
        conn = pymysql.connect(
            host=settings.mysql_host,
            port=settings.mysql_port,
            user=settings.mysql_user,
            password=settings.mysql_password,
            database=settings.mysql_database,
            charset="utf8mb4",
            connect_timeout=5,
        )
        cur = conn.cursor()

        # Totales del mes
        cur.execute("""
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(SUM(tokens_input), 0) AS total_tokens_input,
                COALESCE(SUM(tokens_output), 0) AS total_tokens_output,
                COALESCE(SUM(cost_usd), 0) AS total_cost_usd
            FROM app_llm_usage
            WHERE DATE_FORMAT(timestamp, '%Y-%m') = %s
        """, [month_str])
        totals = cur.fetchone()

        # Por modelo
        cur.execute("""
            SELECT
                model,
                COUNT(*) AS calls,
                COALESCE(SUM(tokens_input), 0) AS tokens_input,
                COALESCE(SUM(tokens_output), 0) AS tokens_output,
                COALESCE(SUM(cost_usd), 0) AS cost_usd,
                ROUND(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) / COUNT(*) * 100, 1) AS success_rate
            FROM app_llm_usage
            WHERE DATE_FORMAT(timestamp, '%Y-%m') = %s
            GROUP BY model
            ORDER BY calls DESC
        """, [month_str])
        rows = cur.fetchall()

        conn.close()

        return LLMCostResponse(
            month=month_str,
            total_calls=int(totals[0]) if totals else 0,
            total_tokens_input=int(totals[1]) if totals else 0,
            total_tokens_output=int(totals[2]) if totals else 0,
            total_cost_usd=float(totals[3]) if totals else 0.0,
            per_model=[
                LLMCostItem(
                    model=r[0],
                    calls=int(r[1]),
                    tokens_input=int(r[2]),
                    tokens_output=int(r[3]),
                    cost_usd=float(r[4]),
                    success_rate=float(r[5]),
                )
                for r in rows
            ],
        )

    except Exception as exc:
        logger.warning("llm_cost: MySQL unavailable, trying JSONL fallback: %s", exc)
        # Fallback: leer del archivo JSONL local
        try:
            import json as _json
            log_path = "/tmp/llm_usage.jsonl"
            calls = []
            with open(log_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        calls.append(_json.loads(line))
            
            # Filtrar por mes actual
            month_prefix = month_str  # "2026-06"
            month_calls = [c for c in calls if c.get("timestamp", "").startswith(month_prefix)]
            
            per_model = {}
            for c in month_calls:
                m = c.get("model", "unknown")
                if m not in per_model:
                    per_model[m] = {"calls": 0, "tokens_input": 0, "tokens_output": 0, "success": 0}
                per_model[m]["calls"] += 1
                per_model[m]["tokens_input"] += c.get("tokens_input", 0)
                per_model[m]["tokens_output"] += c.get("tokens_output", 0)
                if c.get("success"):
                    per_model[m]["success"] += 1

            return LLMCostResponse(
                month=month_str,
                total_calls=len(month_calls),
                total_tokens_input=sum(c.get("tokens_input", 0) for c in month_calls),
                total_tokens_output=sum(c.get("tokens_output", 0) for c in month_calls),
                total_cost_usd=0.0,
                per_model=[
                    LLMCostItem(
                        model=m, calls=v["calls"], tokens_input=v["tokens_input"],
                        tokens_output=v["tokens_output"], cost_usd=0.0,
                        success_rate=round(v["success"] / v["calls"] * 100, 1) if v["calls"] else 100.0,
                    )
                    for m, v in sorted(per_model.items(), key=lambda x: -x[1]["calls"])
                ],
            )
        except Exception as exc2:
            logger.warning("llm_cost: JSONL also unavailable: %s", exc2)
            return LLMCostResponse(
                month=month_str, total_calls=0, total_tokens_input=0,
                total_tokens_output=0, total_cost_usd=0.0, per_model=[],
            )

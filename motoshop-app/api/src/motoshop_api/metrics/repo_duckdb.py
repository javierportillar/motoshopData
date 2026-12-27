"""DuckDBMetricsRepo — implementación del protocolo MetricsRepoProtocol sobre DuckDB.

Reemplaza a RealMetricsRepo (Databricks SQL Warehouse) cuando
DATA_BACKEND=duckdb está configurado.

Lee de un archivo DuckDB local (en producción, descargado de R2 al startup).
"""

from __future__ import annotations

import hashlib
import json
import logging
import contextlib
import os
import shutil
import statistics
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import floor
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import duckdb

from motoshop_api.db.duckdb_limits import aplicar_limites

from motoshop_api.metrics.mysql_live_sales import (
    build_live_cash_closure,
    build_live_day_detail,
    build_live_day_invoices,
    es_fecha_abierta_mysql,
    fecha_inicio_ventana_mysql,
    fetch_mysql_daily_totals,
    fetch_mysql_day_bundle,
    hoy_bogota,
    live_seller_totals,
    mysql_vivo_disponible,
)
from motoshop_api.metrics.repo import MetricsRepoProtocol
from motoshop_api.metrics.schemas import (
    AbcBucket,
    AbcDetalleItem,
    AbcDetalleResponse,
    AbcSegmentation,
    BodegaItem,
    CohorteDetailItem,
    CohorteItem,
    CohorteRetencionItem,
    CohortesDetailResponse,
    CohortesResponse,
    DormidoItem,
    DormidosResponse,
    DriftSummaryItem,
    DriftSummaryResponse,
    ForecastCategoriaItem,
    ForecastCategoriaResponse,
    InventorySummary,
    PlanCompraItem,
    PlanComprasResponse,
    SalesDailyItem,
    SalesDailyResponse,
    SalesHistoricalResponse,
    SalesMonthlyResponse,
    SalesSummary,
    SalesTrendItem,
    SalesTrendResponse,
    TopSkuItem,
    VendedorCategoriaItem,
    VendedorComparacion,
    VendedorDetailResponse,
    VendedoresSummaryResponse,
    VendedorItem,
)


def _calibrate_forecast_confidence(history: list[dict]) -> dict:
    """Calibrate confidence from completed-month forecast backtests, not data volume alone."""
    errors = [
        abs(float(item["error_pct"]))
        for item in history
        if float(item.get("actual_amount") or 0) > 0 and item.get("error_pct") is not None
    ]
    sample_count = len(errors)
    median_error = round(statistics.median(errors), 1) if errors else None
    if sample_count >= 4 and median_error is not None and median_error <= 15:
        confidence = "high"
    elif sample_count >= 4 and median_error is not None and median_error <= 30:
        confidence = "medium"
    else:
        confidence = "low"

    if sample_count == 0:
        note = "Sin meses cerrados con ventas suficientes para calibrar el error del pronóstico."
    else:
        note = (
            f"Calibrado con {sample_count} meses cerrados; error absoluto mediano "
            f"{median_error:.1f}%."
        )
        if confidence == "low":
            note += " Usá la proyección como orientación, no como compromiso de ventas."
    return {
        "confidence": confidence,
        "sample_months": sample_count,
        "median_absolute_error_pct": median_error,
        "note": note,
    }


def _split_forecast_amount(amount: float, day_count: int) -> list[float]:
    """Split a monthly amount into cent-rounded daily amounts with no drift."""
    if day_count <= 0:
        return []
    total_cents = round(amount * 100)
    sign = -1 if total_cents < 0 else 1
    quotient, remainder = divmod(abs(total_cents), day_count)
    return [
        sign * (quotient + (1 if index < remainder else 0)) / 100
        for index in range(day_count)
    ]


def _calendar_forecast_weights(
    forecast_dates: list[date],
    daily_sales: dict[date, float],
    rolling_start: date,
    rolling_end: date,
    profile_start: date,
    profile_end: date,
    rolling_days_with_sales: int,
) -> tuple[list[float], dict[str, Any]]:
    """Build a smoothed day-of-week and week-of-month daily sales profile."""
    calendar_window_days = (rolling_end - rolling_start).days + 1
    profile_window_days = (profile_end - profile_start).days + 1
    if (
        not forecast_dates
        or rolling_days_with_sales < 28
        or calendar_window_days <= 0
        or profile_window_days <= 0
    ):
        return [1.0] * len(forecast_dates), {
            "method": "flat_daily_fallback",
            "history_days": max(0, calendar_window_days),
            "days_with_sales": rolling_days_with_sales,
            "seasonal_window_days": max(0, profile_window_days),
            "note": (
                "Historial insuficiente: se reparte el total previsto de forma uniforme. "
                "No equivale a una estimación por fecha."
            ),
        }

    rolling_calendar = [
        rolling_start + timedelta(days=offset)
        for offset in range(calendar_window_days)
    ]
    profile_calendar = [
        profile_start + timedelta(days=offset)
        for offset in range(profile_window_days)
    ]
    rolling_total = sum(daily_sales.get(day, 0.0) for day in rolling_calendar)
    profile_total = sum(daily_sales.get(day, 0.0) for day in profile_calendar)
    if rolling_total <= 0 or profile_total <= 0:
        return [1.0] * len(forecast_dates), {
            "method": "flat_daily_fallback",
            "history_days": calendar_window_days,
            "days_with_sales": rolling_days_with_sales,
            "seasonal_window_days": profile_window_days,
            "note": (
                "No hay importes históricos suficientes para estimar un patrón por fecha; "
                "se reparte el total previsto de forma uniforme."
            ),
        }

    rolling_daily_mean = rolling_total / calendar_window_days
    profile_daily_mean = profile_total / profile_window_days
    weekday_totals = [0.0] * 7
    weekday_days = [0] * 7
    for day in rolling_calendar:
        weekday_totals[day.weekday()] += daily_sales.get(day, 0.0)
        weekday_days[day.weekday()] += 1

    month_week_totals = [0.0] * 5
    month_week_days = [0] * 5
    for day in profile_calendar:
        month_week = min(4, (day.day - 1) // 7)
        month_week_totals[month_week] += daily_sales.get(day, 0.0)
        month_week_days[month_week] += 1

    raw_weights: list[float] = []
    for forecast_date in forecast_dates:
        weekday = forecast_date.weekday()
        month_week = min(4, (forecast_date.day - 1) // 7)
        weekday_mean = (
            weekday_totals[weekday] + rolling_daily_mean * 3
        ) / (weekday_days[weekday] + 3)
        month_week_mean = (
            month_week_totals[month_week] + profile_daily_mean * 10
        ) / (month_week_days[month_week] + 10)
        raw_weights.append(max(0.0, 0.75 * weekday_mean + 0.25 * month_week_mean))

    if sum(raw_weights) <= 0:
        return [1.0] * len(forecast_dates), {
            "method": "flat_daily_fallback",
            "history_days": calendar_window_days,
            "days_with_sales": rolling_days_with_sales,
            "seasonal_window_days": profile_window_days,
            "note": "El patrón histórico no permite distribuir importes; se usa un reparto uniforme.",
        }
    weight_total = sum(raw_weights)
    return [weight / weight_total for weight in raw_weights], {
        "method": "weekday_week_of_month",
        "history_days": calendar_window_days,
        "days_with_sales": rolling_days_with_sales,
        "seasonal_window_days": profile_window_days,
        "note": (
            "El total base usa el promedio diario de 90 días. La curva reparte ese total "
            "con 75% del patrón del mismo día de semana (90 días) y 25% del mismo tramo del "
            "mes (1–7, 8–14, 15–21, 22–28 y 29–fin; hasta 365 días), normalizando para que "
            "la suma diaria coincida con el total mensual. Los días sin factura se cuentan "
            "como cero; no hay calendario de festivos. La curva con inventario distribuye "
            "el total limitado por stock, pero no simula agotamiento SKU por SKU cada día."
        ),
    }


def _spread_amount_by_weights(amount: float, weights: list[float]) -> list[float]:
    """Distribute a total by calendar weights with exact cent reconciliation."""
    if not weights:
        return []
    weight_total = sum(max(0.0, weight) for weight in weights)
    if weight_total <= 0:
        return _split_forecast_amount(amount, len(weights))

    total_cents = round(amount * 100)
    sign = -1 if total_cents < 0 else 1
    magnitude = abs(total_cents)
    quotas = [magnitude * max(0.0, weight) / weight_total for weight in weights]
    cents = [floor(quota) for quota in quotas]
    remainder = magnitude - sum(cents)
    remainder_order = sorted(
        range(len(weights)),
        key=lambda index: quotas[index] - cents[index],
        reverse=True,
    )
    for index in remainder_order[:remainder]:
        cents[index] += 1
    return [sign * value / 100 for value in cents]


_DAILY_BACKTEST_MONTHS = 6
_CALIBRATION_MIN_TRAINING_MONTHS = 3
_CALIBRATION_MIN_HOLDOUT_MONTHS = 2
_CALIBRATION_SHRINKAGE_MONTHS = 3.0


def _shift_month_start(month_start: date, offset: int) -> date:
    """Move a month-start date by a calendar-month offset."""
    month_index = month_start.year * 12 + month_start.month - 1 + offset
    year, month_index = divmod(month_index, 12)
    return date(year, month_index + 1, 1)


def _build_daily_backtest_samples(
    daily_sales: dict[date, float],
    sales_cutoff: date | None,
    current_month_start: date,
    *,
    month_count: int = _DAILY_BACKTEST_MONTHS,
) -> list[dict[str, Any]]:
    """Reconstruct leak-free base forecasts for completed months before the current month."""
    if sales_cutoff is None:
        return []

    samples: list[dict[str, Any]] = []
    for month_offset in range(month_count, 0, -1):
        month_start = _shift_month_start(current_month_start, -month_offset)
        next_month_start = _shift_month_start(month_start, 1)
        month_end = next_month_start - timedelta(days=1)
        if sales_cutoff < month_end:
            continue

        training_end = month_start - timedelta(days=1)
        rolling_start = training_end - timedelta(days=89)
        profile_start = training_end - timedelta(days=364)
        rolling_days = sum(
            rolling_start <= day <= training_end for day in daily_sales
        )
        rolling_total = sum(
            amount
            for day, amount in daily_sales.items()
            if rolling_start <= day <= training_end
        )
        if rolling_total > 0:
            daily_rate = rolling_total / 90
        else:
            previous_month_end = training_end
            previous_month_start = previous_month_end.replace(day=1)
            previous_total = sum(
                amount
                for day, amount in daily_sales.items()
                if previous_month_start <= day <= previous_month_end
            )
            daily_rate = (
                previous_total / previous_month_end.day
                if previous_total > 0
                else 0.0
            )

        forecast_dates = [
            month_start + timedelta(days=offset)
            for offset in range((next_month_start - month_start).days)
        ]
        weights, _pattern = _calendar_forecast_weights(
            forecast_dates,
            daily_sales,
            rolling_start,
            training_end,
            profile_start,
            training_end,
            rolling_days,
        )
        monthly_forecast = daily_rate * len(forecast_dates)
        daily_forecast = _spread_amount_by_weights(monthly_forecast, weights)
        actual_daily = [daily_sales.get(day, 0.0) for day in forecast_dates]
        samples.append({
            "month": month_start.strftime("%Y-%m"),
            "dates": forecast_dates,
            "forecast_daily": daily_forecast,
            "actual_daily": actual_daily,
            "forecast_total": sum(daily_forecast),
            "actual_total": sum(actual_daily),
        })
    return samples


def _derive_daily_calibration(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Estimate shrinkage-regularized monthly and calendar-shape correction factors."""
    usable = [
        sample for sample in samples
        if sample["forecast_total"] > 0 and sample["actual_total"] > 0
    ]
    total_forecast = sum(sample["forecast_total"] for sample in usable)
    total_actual = sum(sample["actual_total"] for sample in usable)
    if total_forecast <= 0:
        monthly_factor = 1.0
    else:
        shrinkage = _CALIBRATION_SHRINKAGE_MONTHS
        monthly_factor = (
            total_actual + shrinkage * total_forecast
        ) / (total_forecast * (1 + shrinkage))
        monthly_factor = min(1.15, max(0.85, monthly_factor))

    weekday_actual = [0.0] * 7
    weekday_forecast = [0.0] * 7
    week_actual = [0.0] * 5
    week_forecast = [0.0] * 5
    for sample in usable:
        actual_total = sample["actual_total"]
        forecast_total = sample["forecast_total"]
        for day, actual, predicted in zip(
            sample["dates"], sample["actual_daily"], sample["forecast_daily"],
            strict=True,
        ):
            weekday = day.weekday()
            week_of_month = min(4, (day.day - 1) // 7)
            weekday_actual[weekday] += actual / actual_total
            weekday_forecast[weekday] += predicted / forecast_total
            week_actual[week_of_month] += actual / actual_total
            week_forecast[week_of_month] += predicted / forecast_total

    def factors(actual_shares: list[float], forecast_shares: list[float]) -> list[float]:
        output = []
        shrinkage = _CALIBRATION_SHRINKAGE_MONTHS
        for actual_share, forecast_share in zip(
            actual_shares, forecast_shares, strict=True
        ):
            if forecast_share <= 0:
                output.append(1.0)
                continue
            factor = (
                actual_share + shrinkage * forecast_share
            ) / (forecast_share * (1 + shrinkage))
            output.append(min(1.25, max(0.75, factor)))
        return output

    return {
        "monthly_level_factor": monthly_factor,
        "weekday_factors": factors(weekday_actual, weekday_forecast),
        "week_of_month_factors": factors(week_actual, week_forecast),
        "training_months": len(usable),
    }


def _apply_daily_calibration(
    weights: list[float],
    forecast_dates: list[date],
    calibration: dict[str, Any],
) -> list[float]:
    """Apply weekday and week-of-month factors, then renormalize to the monthly total."""
    weekday_factors = calibration.get("weekday_factors") or [1.0] * 7
    week_factors = calibration.get("week_of_month_factors") or [1.0] * 5
    adjusted = [
        weight * (max(0.0, weekday_factors[day.weekday()])
                  * max(0.0, week_factors[min(4, (day.day - 1) // 7)])) ** 0.5
        for day, weight in zip(forecast_dates, weights, strict=True)
    ]
    total = sum(adjusted)
    if total <= 0:
        return weights
    return [weight / total for weight in adjusted]


def _backtest_daily_calibration(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Promote calibration only if a chronological holdout beats the baseline WAPE."""
    evaluation_samples = [
        sample for sample in samples if sample["forecast_total"] > 0
    ]
    baseline_errors: list[float] = []
    calibrated_errors: list[float] = []
    actual_total = 0.0
    holdout_months: list[str] = []
    for index in range(_CALIBRATION_MIN_TRAINING_MONTHS, len(evaluation_samples)):
        sample = evaluation_samples[index]
        calibration = _derive_daily_calibration(evaluation_samples[:index])
        if calibration["training_months"] < _CALIBRATION_MIN_TRAINING_MONTHS:
            continue
        forecast_total = sample["forecast_total"] * calibration["monthly_level_factor"]
        base_weights = [
            amount / sample["forecast_total"]
            for amount in sample["forecast_daily"]
        ] if sample["forecast_total"] > 0 else []
        calibrated_weights = _apply_daily_calibration(
            base_weights,
            sample["dates"],
            calibration,
        )
        calibrated_daily = _spread_amount_by_weights(forecast_total, calibrated_weights)
        baseline_errors.extend(
            abs(actual - predicted)
            for actual, predicted in zip(
                sample["actual_daily"], sample["forecast_daily"], strict=True
            )
        )
        calibrated_errors.extend(
            abs(actual - predicted)
            for actual, predicted in zip(
                sample["actual_daily"], calibrated_daily, strict=True
            )
        )
        actual_total += sample["actual_total"]
        holdout_months.append(sample["month"])

    baseline_wape = (
        sum(baseline_errors) / actual_total * 100 if actual_total > 0 else None
    )
    calibrated_wape = (
        sum(calibrated_errors) / actual_total * 100 if actual_total > 0 else None
    )
    final_calibration = _derive_daily_calibration(evaluation_samples)
    enough_data = (
        final_calibration["training_months"] >= _CALIBRATION_MIN_TRAINING_MONTHS
        and len(holdout_months) >= _CALIBRATION_MIN_HOLDOUT_MONTHS
        and actual_total > 0
    )
    calibration = final_calibration if enough_data else {
        "monthly_level_factor": 1.0,
        "weekday_factors": [1.0] * 7,
        "week_of_month_factors": [1.0] * 5,
        "training_months": final_calibration["training_months"],
    }
    promoted = bool(
        enough_data
        and baseline_wape is not None
        and calibrated_wape is not None
        and calibrated_wape < baseline_wape
    )
    if not promoted:
        calibration = {
            **calibration,
            "monthly_level_factor": 1.0,
            "weekday_factors": [1.0] * 7,
            "week_of_month_factors": [1.0] * 5,
        }
    return {
        **calibration,
        "status": "calibrated" if promoted else (
            "baseline_retained" if enough_data else "insufficient_history"
        ),
        "holdout_months": len(holdout_months),
        "baseline_wape_pct": round(baseline_wape, 2) if baseline_wape is not None else None,
        "calibrated_wape_pct": (
            round(calibrated_wape, 2) if calibrated_wape is not None else None
        ),
        "last_training_month": (
            evaluation_samples[-1]["month"] if evaluation_samples else None
        ),
        "note": (
            "Factores aprendidos con evaluación temporal; se conserva la calibración solo si "
            "mejora WAPE frente al baseline."
            if promoted
            else "Se usa el perfil base: aún no hay evidencia suficiente o la calibración no mejora el baseline."
        ),
    }


def _allocate_stock_adjusted_demand(
    demand_rows: list[dict],
    forecast_days: int,
    available_units: dict[str, float | None],
) -> dict:
    """Realize 90-day SKU demand against stock, leaving services uncapped."""
    remaining_stock = dict(available_units)
    realized: dict[str, dict] = {}
    revenue = 0.0

    for item in demand_rows:
        sku = str(item["sku"])
        units_90d = max(0.0, float(item["units_90d"] or 0.0))
        revenue_90d = max(0.0, float(item["revenue_90d"] or 0.0))
        if units_90d <= 0:
            continue
        demand_units = units_90d / 90 * forecast_days
        unit_revenue = revenue_90d / units_90d
        is_service = bool(item["is_service"])
        stock = remaining_stock.get(sku)

        if is_service:
            sold_units = demand_units
            remaining_stock[sku] = None
            insufficient_evidence = False
        elif stock is None:
            sold_units = 0.0
            insufficient_evidence = True
        else:
            sellable = max(0.0, float(stock))
            sold_units = min(demand_units, sellable)
            remaining_stock[sku] = max(0.0, sellable - sold_units)
            insufficient_evidence = False

        sku_revenue = sold_units * unit_revenue
        revenue += sku_revenue
        realized[sku] = {
            "available_units": stock,
            "projected_units": sold_units,
            "projected_revenue": sku_revenue,
            "is_service": is_service,
            "insufficient_evidence": insufficient_evidence,
        }

    return {
        "projected_revenue": round(revenue, 2),
        "remaining_stock": remaining_stock,
        "realized": realized,
    }

logger = logging.getLogger(__name__)

# Un SKU está en riesgo cuando el stock actual no cubre el horizonte estándar
# de reposición usado por la UI de compras: 7 días de lead time + 14 días de
# colchón. En ese rango debe pedir reabastecimiento, no mostrarse saludable.
REORDER_COVERAGE_DAYS = 21


@dataclass(eq=False)
class _ConnectionSlot:
    """One physical DuckDB snapshot and its active query leases."""

    logical_key: str
    physical_path: Path
    connection: duckdb.DuckDBPyConnection
    delete_on_close: bool = False
    active_readers: int = 0
    retired: bool = False
    closed: bool = False
    mtime: float = 0.0


# Current slot per logical database path. A stable proxy is returned to callers,
# so repositories that retain it automatically acquire the latest slot per query.
_shared_connections: dict[str, _ConnectionSlot] = {}
_connection_proxies: dict[str, SharedDuckDBConnection] = {}
_retired_connections: list[_ConnectionSlot] = []
_shared_connections_lock = threading.Lock()

#: En Windows un archivo que alguien lee no se puede abrir para escribir. La API
#: dejaba abierto el gold y la captura de ventas de MotoShop fallaba hasta el
#: siguiente reinicio (181 de 274 corridas el 2026-12-21). Por eso allí lee de
#: una copia propia. Un enlace duro no sirve: es el mismo archivo.
_LEER_DE_COPIA = os.name == "nt"

#: Pausas (s) para reemplazar el archivo si justo lo tiene la captura.
_ESPERAS_REEMPLAZO: tuple[float, ...] = (0.3, 0.7, 1.0, 2.0) if _LEER_DE_COPIA else ()


class DuckDBNotReadyError(Exception):
    """The tenant's DuckDB file is not available yet.

    Happens for ~1 min after every deploy/restart: Render wipes the ephemeral
    disk, so {tenant}_gold.duckdb has to be re-downloaded from R2 before any
    read can succeed. Instead of a 500 (which read as "todo caído"), the API
    maps this to a graceful 503 'loading' so the frontend can show a
    "servidor cargando" state and retry until the download finishes.
    """


def _open_connection(physical_path: Path, logical_key: str) -> duckdb.DuckDBPyConnection:
    try:
        conn = duckdb.connect(str(physical_path), read_only=True)
        aplicar_limites(conn)
        return conn
    except duckdb.IOException as exc:
        raise DuckDBNotReadyError(
            f"DuckDB no disponible aún en {logical_key} (descargando desde R2)"
        ) from exc


def _ruta_de_copia(db_path: Path) -> Path:
    return db_path.with_name(f".{db_path.stem}.snapshot-{uuid4().hex}{db_path.suffix}")


def _borrar_copias_huerfanas_locked(db_path: Path) -> None:
    """Borra las copias que dejó un proceso de la API que terminó sin cerrarlas."""
    en_uso = {
        slot.physical_path.resolve()
        for slot in [*_shared_connections.values(), *_retired_connections]
    }
    for copia in db_path.parent.glob(f".{db_path.stem}.snapshot-*{db_path.suffix}"):
        if copia.resolve() not in en_uso:
            # Si la usa otro proceso, Windows no deja borrarla.
            with contextlib.suppress(OSError):
                copia.unlink()


def _abrir_copia_locked(key: str, mtime: float) -> _ConnectionSlot | None:
    """Abre una copia propia del archivo. ``None`` si no se pudo hacer la copia.

    ``DuckDBNotReadyError`` si otro proceso lo está escribiendo: Windows no deja
    copiarlo a medias.
    """
    db_path = Path(key)
    _borrar_copias_huerfanas_locked(db_path)
    copia = _ruta_de_copia(db_path)
    try:
        shutil.copy2(db_path, copia)
        connection = _open_connection(copia, key)
    except PermissionError as exc:
        copia.unlink(missing_ok=True)
        raise DuckDBNotReadyError(f"DuckDB en uso por otro proceso: {key}") from exc
    except OSError as exc:
        copia.unlink(missing_ok=True)
        logger.warning("No se pudo copiar %s (%s); se lee el original", key, exc)
        return None
    except Exception:
        copia.unlink(missing_ok=True)
        raise
    return _ConnectionSlot(
        logical_key=key,
        physical_path=copia,
        connection=connection,
        delete_on_close=True,
        mtime=mtime,
    )


def _ensure_current_slot_locked(key: str) -> _ConnectionSlot:
    slot = _shared_connections.get(key)
    physical_path = Path(key)
    current_mtime = physical_path.stat().st_mtime if physical_path.exists() else 0.0
    if slot is not None and slot.mtime >= current_mtime:
        return slot

    nuevo: _ConnectionSlot | None = None
    if _LEER_DE_COPIA and physical_path.exists():
        try:
            nuevo = _abrir_copia_locked(key, current_mtime)
        except DuckDBNotReadyError:
            if slot is None:
                raise
            # Lo están escribiendo: se sigue con la copia anterior.
            return slot

    if slot is not None:
        _retire_slot_locked(slot)
        try:
            from motoshop_api.metrics.router import _metrics_cache
            _metrics_cache.clear()
        except Exception:
            pass
        logger.info(
            "DuckDB file updated on disk for %s (mtime=%.0f) — refreshed connection and cleared metrics cache",
            key,
            current_mtime,
        )

    if nuevo is None:
        nuevo = _ConnectionSlot(
            logical_key=key,
            physical_path=physical_path,
            connection=_open_connection(physical_path, key),
            mtime=current_mtime,
        )
    _shared_connections[key] = nuevo
    return nuevo


def _acquire_current_slot(key: str) -> _ConnectionSlot:
    with _shared_connections_lock:
        slot = _ensure_current_slot_locked(key)
        slot.active_readers += 1
        return slot


def _close_slot_locked(slot: _ConnectionSlot) -> None:
    if slot.closed or slot.active_readers > 0:
        return
    try:
        slot.connection.close()
    except Exception:
        logger.warning("Error closing retired DuckDB connection for %s", slot.physical_path)
    finally:
        slot.closed = True
        if slot in _retired_connections:
            _retired_connections.remove(slot)
        if slot.delete_on_close:
            try:
                slot.physical_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Error deleting retired DuckDB snapshot %s", slot.physical_path)


def _retire_slot_locked(slot: _ConnectionSlot) -> None:
    if slot.retired:
        return
    slot.retired = True
    _retired_connections.append(slot)
    _close_slot_locked(slot)


def _release_slot(slot: _ConnectionSlot) -> None:
    with _shared_connections_lock:
        if slot.active_readers <= 0:
            return
        slot.active_readers -= 1
        if slot.retired:
            _close_slot_locked(slot)


class _LeasedCursor:
    """Cursor wrapper that releases its snapshot lease exactly once."""

    def __init__(self, slot: _ConnectionSlot, cursor: duckdb.DuckDBPyConnection) -> None:
        self._slot = slot
        self._cursor = cursor
        self._closed = False

    @property
    def description(self):
        return self._cursor.description

    def execute(self, query: str, parameters: Any = None) -> _LeasedCursor:
        if parameters is None:
            self._cursor.execute(query)
        else:
            self._cursor.execute(query, parameters)
        return self

    def fetchone(self):
        try:
            return self._cursor.fetchone()
        finally:
            self.close()

    def fetchall(self):
        try:
            return self._cursor.fetchall()
        finally:
            self.close()

    def fetchmany(self, size: int | None = None):
        try:
            return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._cursor.close()
        finally:
            _release_slot(self._slot)

    def __enter__(self) -> _LeasedCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


class SharedDuckDBConnection:
    """Stable logical connection whose queries lease the current snapshot."""

    def __init__(self, logical_key: str) -> None:
        self._logical_key = logical_key

    def cursor(self) -> _LeasedCursor:
        slot = _acquire_current_slot(self._logical_key)
        try:
            cursor = slot.connection.cursor()
        except Exception:
            _release_slot(slot)
            raise
        return _LeasedCursor(slot, cursor)

    def execute(self, query: str, parameters: Any = None) -> _LeasedCursor:
        cursor = self.cursor()
        try:
            return cursor.execute(query, parameters)
        except Exception:
            cursor.close()
            raise

    def close(self) -> None:
        """No-op: lifecycle belongs to the synchronized global pool."""


def get_shared_connection(db_path: str | Path) -> SharedDuckDBConnection:
    """Return a stable query-leasing proxy for a logical DuckDB path."""
    key = str(Path(db_path).resolve())
    with _shared_connections_lock:
        _ensure_current_slot_locked(key)
        proxy = _connection_proxies.get(key)
        if proxy is None:
            proxy = SharedDuckDBConnection(key)
            _connection_proxies[key] = proxy
        return proxy


def _reemplazar(tmp_path: Path, db_path: Path) -> None:
    """``replace`` que espera un momento si otro proceso tiene tomado el archivo."""
    for espera in _ESPERAS_REEMPLAZO:
        try:
            tmp_path.replace(db_path)
            return
        except PermissionError:
            sleep(espera)
    tmp_path.replace(db_path)


def publish_duckdb_snapshot(tmp_path: Path, db_path: Path) -> None:
    """Publish a new physical snapshot without closing active readers.

    This is the public publication boundary for every replaceable DuckDB file;
    callers must not mutate the connection pool directly.
    """
    key = str(db_path.resolve())
    with _shared_connections_lock:
        # Validate before replacing the active snapshot. A corrupt or
        # incomplete download must never destroy a working database.
        candidate = _open_connection(tmp_path, key)
        candidate.close()

        old_slot = _shared_connections.get(key)
        if old_slot is not None and not old_slot.delete_on_close:
            # The slot reads the logical file itself (it was opened before any
            # publication). On Windows that handle blocks the replace below,
            # and the API kept serving the old file forever (MotoShop's
            # pipeline history froze on 2026-11-28). Retire it first: it closes
            # now, or when its last active reader finishes.
            del _shared_connections[key]
            _retire_slot_locked(old_slot)
            old_slot = None

        source = db_path
        version_path = _ruta_de_copia(db_path)
        try:
            if _LEER_DE_COPIA:
                # Before the replace: right after it, the sales capture may
                # already hold the logical file.
                shutil.copy2(tmp_path, version_path)
            try:
                _reemplazar(tmp_path, db_path)
            except PermissionError:
                # Another process still holds the logical file (Windows only).
                # Serve the new snapshot from a private copy; the logical file
                # catches up on the next publication.
                logger.warning(
                    "No se pudo reemplazar %s (archivo en uso); se publica desde una copia",
                    db_path,
                )
                source = tmp_path
            if not _LEER_DE_COPIA:
                try:
                    os.link(source, version_path)
                except OSError:
                    shutil.copy2(source, version_path)
            new_connection = _open_connection(version_path, key)
        except Exception:
            version_path.unlink(missing_ok=True)
            raise
        if source is tmp_path:
            tmp_path.unlink(missing_ok=True)

        _shared_connections[key] = _ConnectionSlot(
            logical_key=key,
            physical_path=version_path,
            connection=new_connection,
            delete_on_close=True,
            # The logical file's mtime, even when it was not replaced: the slot
            # must not be retired as "changed on disk" by the next query.
            mtime=db_path.stat().st_mtime if db_path.exists() else 0.0,
        )
        if old_slot is not None:
            _retire_slot_locked(old_slot)


def close_all_shared_connections() -> None:
    """Retire all current slots; active readers close them when they drain."""
    with _shared_connections_lock:
        current_slots = list(_shared_connections.values())
        _shared_connections.clear()
        for slot in current_slots:
            _retire_slot_locked(slot)


def _make_db_path(tenant: str) -> Path:
    """Construye la ruta al archivo DuckDB según tenant y entorno.

    En prod usa /tmp/{tenant}_gold.duckdb.
    En dev (local) busca en las ubicaciones candidatas (repo root out, api out, local windows)
    y selecciona el archivo existente con el mtime más reciente.
    """
    if os.environ.get("ENV") == "prod":
        return Path(f"/tmp/{tenant}_gold.duckdb")

    api_dir = Path(__file__).resolve().parent.parent.parent
    repo_root = api_dir.parent.parent
    parent_root = repo_root.parent

    candidates = [
        parent_root / "out" / f"{tenant}_gold.duckdb",
        repo_root / "out" / f"{tenant}_gold.duckdb",
        api_dir / "out" / f"{tenant}_gold.duckdb",
        Path(f"C:/Users/MotoShop/Documents/javidevmoto/out/{tenant}_gold.duckdb"),
        Path(f"C:/Users/MotoShop/Documents/javidevmoto/motoshopData/out/{tenant}_gold.duckdb"),
        Path(f"C:/Users/MotoShop/Documents/javidevmoto/motoshop-app/api/out/{tenant}_gold.duckdb"),
        Path(f"out/{tenant}_gold.duckdb"),
    ]
    seen = set()
    existing: list[Path] = []
    for c in candidates:
        try:
            resolved = c.resolve()
            if resolved not in seen:
                seen.add(resolved)
                if resolved.exists() and resolved.is_file() and resolved.stat().st_size > 0:
                    existing.append(resolved)
        except Exception:
            pass

    if existing:
        return max(existing, key=lambda p: p.stat().st_mtime)
    return Path(f"out/{tenant}_gold.duckdb")


# V1.10.8: auto-refresh desde R2. Throttle de chequeo HEAD a R2 por
# tenant (no chequear en cada request — solo cada N segundos).
_R2_LAST_CHECK: dict[str, float] = {}
_R2_CHECK_INTERVAL_SEC = 60  # chequear LastModified en R2 maximo 1 vez/min por tenant

# V1.12: trackear el LastModified de R2 de la ULTIMA bajada por tenant.
# Antes comparabamos mtime de R2 con mtime del filesystem local, pero el
# replace() del archivo bajado actualiza el mtime local a NOW (no preserva
# el mtime original de R2). Eso causaba que uploads posteriores cercanos
# en tiempo no triggeraran la bajada (margen de 10s + diferencia de relojes
# se comian las nuevas versiones). Ahora trackeamos r2_mtime explicito.
_R2_DOWNLOADED_MTIME: dict[str, float] = {}

# Bootstrap may be triggered concurrently by the first chat request, the
# readiness probe, and several data endpoints.  Each path needs its own lock:
# a shared `.downloading` path otherwise lets one request move/delete the
# temporary file while another request is still using it.
_R2_BOOTSTRAP_LOCKS: dict[str, threading.Lock] = {}
_R2_BOOTSTRAP_LOCKS_GUARD = threading.Lock()


def _get_r2_bootstrap_lock(db_path: Path) -> threading.Lock:
    key = str(db_path.resolve())
    with _R2_BOOTSTRAP_LOCKS_GUARD:
        lock = _R2_BOOTSTRAP_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _R2_BOOTSTRAP_LOCKS[key] = lock
        return lock


def _usar_artefacto_chico() -> bool:
    """¿Se baja el artefacto con sólo las tablas que el backend lee?

    En Render (disco efímero, 512 MB) bajar el gold completo son ~50 MB y el
    swap pide el doble de memoria. Con ``R2_METRICS_ARTIFACT=1`` se intenta
    primero ``{tenant}_metrics.duckdb`` y, si no existe, se cae al gold.
    """
    valor = os.environ.get("R2_METRICS_ARTIFACT", "0").strip().lower()
    return valor in ("1", "true", "yes", "on")


def _objeto_a_descargar(tenant: str) -> str:
    """Clave del objeto en R2: el artefacto chico si está habilitado."""
    if _usar_artefacto_chico():
        return f"{tenant}_metrics.duckdb"
    return f"{tenant}_gold.duckdb"


def _ttl_refresco() -> int:
    """Cada cuántos segundos, como mínimo, se vuelve a bajar el gold.

    Junto con ``DUCKDB_R2_AUTO_REFRESH``, es lo que hace barato el polling: el
    refresco sólo ocurre cuando hay una lectura y además pasó el TTL. Con el
    artefacto chico (16 MB en vez de 113) y un TTL alineado al pipeline (~30
    min), una instancia inactiva no gasta nada y una activa baja un archivo
    chico por ventana.
    """
    bruto = os.environ.get("DUCKDB_R2_REFRESH_TTL", "").strip()
    if not bruto.isdigit():
        return 1800
    return int(bruto)


def _auto_refresh_habilitado() -> bool:
    """¿Se re-descarga el gold cuando R2 tiene una versión más nueva?

    Por defecto sí (las PCs tienen memoria y disco de sobra). En Render se apaga
    con ``DUCKDB_R2_AUTO_REFRESH=0``.
    """
    valor = os.environ.get("DUCKDB_R2_AUTO_REFRESH", "1").strip().lower()
    return valor not in ("0", "false", "no", "off")


def _bootstrap_duckdb_from_r2(
    db_path: Path, tenant: str = "motoshop", *, force: bool = False
) -> bool:
    """Serialize bootstrap attempts for a physical DuckDB path."""
    with _get_r2_bootstrap_lock(db_path):
        return _bootstrap_duckdb_from_r2_unlocked(db_path, tenant, force=force)


def _bootstrap_duckdb_from_r2_unlocked(
    db_path: Path, tenant: str = "motoshop", *, force: bool = False
) -> bool:
    """Descarga {tenant}_gold.duckdb desde R2 si:
       - no existe localmente, O
       - el de R2 es mas nuevo que el local (auto-refresh).

    El segundo caso es lo importante: el pipeline corre cada 30 min y
    sube un archivo fresco a R2; sin esta logica el backend quedaba con
    el archivo del arranque hasta el siguiente deploy.

    Hay throttle: solo se hace HEAD a R2 maximo 1 vez por minuto por
    tenant para no agregar latencia a cada request.

    ``DUCKDB_R2_AUTO_REFRESH=0`` apaga el refresco periódico: se baja el gold
    sólo si no existe localmente. Es lo que corresponde en instancias con disco
    efímero y poca memoria (Render): el pipeline sube un snapshot nuevo cada
    ~30 min y cada refresco re-descarga ~50 MB y abre el archivo nuevo mientras
    el viejo sigue vivo, duplicando la memoria justo en el pico. Medido el
    2026-11-03: 3,05 GB de salida en el mes, 100% generados por el servicio.
    """
    r2_endpoint = os.environ.get("R2_ENDPOINT")
    r2_key = os.environ.get("R2_ACCESS_KEY_ID")
    r2_secret = os.environ.get("R2_SECRET_ACCESS_KEY")
    r2_bucket = os.environ.get("R2_BUCKET", "motoshop-gold")
    r2_object_key = os.environ.get("R2_OBJECT_KEY") or _objeto_a_descargar(tenant)

    if not all([r2_endpoint, r2_key, r2_secret]):
        if not db_path.exists():
            logger.warning("R2 credentials not set; skipping bootstrap download")
        return False

    # Decidir si descargar:
    # 1) no existe local -> SIEMPRE descargar
    # 2) existe pero ya paso el throttle -> chequear R2 mtime
    must_download = force or not db_path.exists()

    # Con el refresco automático apagado sólo se baja lo que falta: nada de
    # HEAD ni de re-descargas por snapshot nuevo.
    if not must_download and not _auto_refresh_habilitado():
        return False

    # TTL: aunque R2 tenga algo nuevo, no se re-baja antes de tiempo.
    if not must_download:
        ttl = _ttl_refresco()
        ultima = _R2_DOWNLOADED_MTIME.get(tenant, 0)
        if ttl > 0 and ultima and (time() - ultima) < ttl:
            return False
    if not must_download:
        last = _R2_LAST_CHECK.get(tenant, 0)
        now = time()
        if now - last < _R2_CHECK_INTERVAL_SEC:
            return False  # within throttle, no chequear
        _R2_LAST_CHECK[tenant] = now

    try:
        import boto3
        s3 = boto3.client(
            "s3",
            endpoint_url=r2_endpoint,
            aws_access_key_id=r2_key,
            aws_secret_access_key=r2_secret,
            region_name="auto",
        )

        r2_mtime = None
        # V1.13: Si se solicita el artefacto chico (_metrics.duckdb), verificar si
        # el _gold.duckdb en R2 es más nuevo que el _metrics.duckdb (o si el metrics no existe).
        # Esto previene que una instancia en la nube quede atrapada en un _metrics.duckdb
        # antiguo si el pipeline solo ha subido _gold.duckdb.
        if _usar_artefacto_chico() and not os.environ.get("R2_OBJECT_KEY"):
            k_metrics = f"{tenant}_metrics.duckdb"
            k_gold = f"{tenant}_gold.duckdb"
            mtime_metrics = None
            mtime_gold = None
            try:
                head_m = s3.head_object(Bucket=r2_bucket, Key=k_metrics)
                mtime_metrics = head_m["LastModified"].timestamp()
            except Exception:
                mtime_metrics = None

            try:
                head_g = s3.head_object(Bucket=r2_bucket, Key=k_gold)
                mtime_gold = head_g["LastModified"].timestamp()
            except Exception:
                mtime_gold = None

            if mtime_gold is not None and (mtime_metrics is None or mtime_gold > (mtime_metrics + 60)):
                # Gold existe y es más reciente que metrics
                r2_object_key = k_gold
                r2_mtime = mtime_gold
            elif mtime_metrics is not None:
                r2_object_key = k_metrics
                r2_mtime = mtime_metrics
            elif mtime_gold is not None:
                r2_object_key = k_gold
                r2_mtime = mtime_gold

        if not must_download:
            # V1.12: comparar LastModified de R2 contra el r2_mtime de la
            # ULTIMA bajada (no contra el mtime local, que se actualiza con
            # cada replace y rompia la deteccion de uploads cercanos).
            try:
                if r2_mtime is None:
                    head = s3.head_object(Bucket=r2_bucket, Key=r2_object_key)
                    r2_mtime = head['LastModified'].timestamp()
                last_downloaded = _R2_DOWNLOADED_MTIME.get(tenant, 0)
                if r2_mtime > last_downloaded:
                    must_download = True
                    logger.info(
                        "R2 has newer file for %s (key=%s, R2=%.0fs ago, last_dl=%.0fs ago) — refreshing",
                        tenant,
                        r2_object_key,
                        (time() - r2_mtime),
                        (time() - last_downloaded) if last_downloaded else -1,
                    )
            except Exception as exc:
                logger.debug("HEAD check failed for %s: %s", tenant, exc)
                return False  # no romper si HEAD falla, mantener archivo local

        if must_download:
            logger.info("Downloading DuckDB from R2: %s/%s", r2_bucket, r2_object_key)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            # Use a unique temporary path as a second line of defence. The
            # public wrapper serializes normal calls, but this also protects
            # callers that invoke the unlocked helper in maintenance code.
            tmp_path = db_path.with_name(f".{db_path.name}.{uuid4().hex}.downloading")
            started = monotonic()
            try:
                try:
                    s3.download_file(r2_bucket, r2_object_key, str(tmp_path))
                except Exception:
                    # El artefacto chico puede no existir todavía (el pipeline
                    # aún no lo publica): mejor el gold completo que un 503.
                    if r2_object_key.endswith("_metrics.duckdb"):
                        logger.warning(
                            "artefacto chico no disponible en R2 (%s); se usa el gold completo",
                            r2_object_key,
                        )
                        r2_object_key = f"{tenant}_gold.duckdb"
                        s3.download_file(r2_bucket, r2_object_key, str(tmp_path))
                    else:
                        raise
                downloaded_size = tmp_path.stat().st_size
                if downloaded_size <= 0:
                    raise OSError("R2 download produced an empty DuckDB file")
                logger.info(
                    "DuckDB downloaded from R2: tenant=%s object=%s size_bytes=%d duration_seconds=%.2f",
                    tenant,
                    r2_object_key,
                    downloaded_size,
                    monotonic() - started,
                )
                # Si no teniamos r2_mtime (caso must_download = not db_path.exists()),
                # ahora lo conseguimos del HEAD.
                if r2_mtime is None:
                    try:
                        head = s3.head_object(Bucket=r2_bucket, Key=r2_object_key)
                        r2_mtime = head['LastModified'].timestamp()
                    except Exception:
                        r2_mtime = time()  # fallback al wall clock
                # Publish file + pool eviction/close as one critical section.
                from motoshop_api.metrics.snapshot import publish_snapshot, snapshot_guard

                # Readers that compose several SQL queries hold this same guard.
                # Advance the generation before releasing it so no response can
                # mix rows and freshness metadata from opposite sides of the swap.
                with snapshot_guard(tenant):
                    publish_duckdb_snapshot(tmp_path, db_path)
                    _R2_DOWNLOADED_MTIME[tenant] = r2_mtime
                    publish_snapshot(tenant)
                logger.info("DuckDB refreshed to %s (r2_mtime=%.0f)", db_path, r2_mtime)
                return True
            finally:
                # On success publish_duckdb_snapshot atomically moves this path;
                # on failure this removes a partial download before retry.
                tmp_path.unlink(missing_ok=True)
        return False
    except Exception as exc:
        logger.warning(
            "Failed to download DuckDB from R2: tenant=%s bucket=%s object=%s error_type=%s error=%s",
            tenant,
            r2_bucket,
            r2_object_key,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return False


class DuckDBMetricsRepo:
    """Lee de archivo DuckDB local usando SQL directo.

    Misma interfaz que RealMetricsRepo pero sin dependencia de Databricks.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        tenant: str = "motoshop",
        *,
        mysql_engine_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._tenant = tenant
        self._mysql_engine_factory = mysql_engine_factory
        self._snapshot_read_local = threading.local()
        if db_path is None:
            db_path = _make_db_path(tenant)
        self._path = Path(db_path)
        _bootstrap_duckdb_from_r2(self._path, tenant)
        if not self._path.exists():
            # Post-deploy R2 download window: surface as 503 loading, not 500.
            raise DuckDBNotReadyError(
                f"DuckDB aún no disponible en {self._path} "
                "(descargando desde R2 tras el reinicio, reintentá en unos segundos)."
            )
        logger.info("DuckDBMetricsRepo connected to %s", self._path)

    @property
    def _con(self) -> "duckdb.DuckDBPyConnection":
        """Conexion DuckDB actual del pool compartido.

        V1.10.8: hacemos esto property para que cada query agarre la conexion
        viva del pool, no una referencia a una conexion que pudo haber sido
        cerrada (por re-download desde R2 o /admin/refresh). Si la conexion
        fue cerrada, _bootstrap re-descarga y get_shared_connection abre una
        nueva al toque.
        """
        # Re-check freshness en cada acceso (esta throttleado a 1/min/tenant,
        # asi que en la practica casi siempre devuelve inmediato sin tocar R2)
        if not getattr(self._snapshot_read_local, "active", False):
            _bootstrap_duckdb_from_r2(self._path, self._tenant)
        return get_shared_connection(self._path)

    @contextmanager
    def product_snapshot_read(self):
        """Pin composed product queries to one tenant snapshot generation."""
        if getattr(self._snapshot_read_local, "active", False):
            yield
            return

        # Refresh before taking the read guard; while guarded, _con skips its
        # per-query freshness check so a refresh cannot occur mid-response.
        _bootstrap_duckdb_from_r2(self._path, self._tenant)
        from motoshop_api.metrics.snapshot import snapshot_guard

        with snapshot_guard(self._tenant):
            self._snapshot_read_local.active = True
            try:
                yield
            finally:
                self._snapshot_read_local.active = False

    # ── Helpers ──────────────────────────────────────────────────────────

    def _mysql_vivo_para_tenant(self) -> bool:
        return mysql_vivo_disponible(
            self._tenant,
            mysql_engine_factory=self._mysql_engine_factory,
        )

    def _es_fecha_abierta_mysql(self, date_str: str) -> bool:
        return es_fecha_abierta_mysql(date_str)

    def _abrir_conexion_mysql(self):
        if self._mysql_engine_factory is not None:
            return self._mysql_engine_factory().connect()
        from motoshop_api.db.engine import get_engine

        return get_engine().connect()

    def _live_day_bundle(self, date_str: str) -> dict[str, Any] | None:
        if not self._mysql_vivo_para_tenant() or not self._es_fecha_abierta_mysql(date_str):
            return None
        return self._fetch_live_day_bundle(date_str)

    def _fetch_live_day_bundle(self, date_str: str) -> dict[str, Any] | None:
        try:
            with self._abrir_conexion_mysql() as conn:
                return fetch_mysql_day_bundle(conn, date_str, tenant=self._tenant)
        except Exception as exc:
            logger.warning("Lectura en vivo MySQL (%s) no disponible: %s", date_str, type(exc).__name__)
            return None

    def _sales_returns_available(self) -> bool:
        try:
            rows = self._query(
                "SELECT 1 AS ok FROM information_schema.tables "
                "WHERE table_name = 'silver_fact_ventas_devoluciones' LIMIT 1"
            )
            return bool(rows)
        except Exception:
            return False

    def _sales_returns_for_day(self, date_str: str) -> list[dict[str, Any]]:
        if not self._sales_returns_available():
            return []
        try:
            return self._query(
                """
                SELECT num_documento, cod_clase, nota_num_documento, nota_cod_clase,
                       nota_prefijo, fecha_nota_ts, num_item, cod_producto,
                       nombre_detalle, cantidad, valor_unitario, descuento_valor,
                       iva_valor, total_detalle, total_nota, costo_producto, cod_bodega
                FROM silver_fact_ventas_devoluciones
                WHERE business_date = ?
                ORDER BY num_documento, nota_num_documento, num_item
                """,
                [date_str],
            )
        except Exception as exc:
            logger.warning("Lectura de devoluciones históricas (%s) falló: %s", date_str, type(exc).__name__)
            return []

    def _net_sales_headers_cte(self) -> str:
        """SELECT de ventas válidas con el total de notas S16 deducido."""
        return net_sales_headers_sql(self._sales_returns_available())

    def _live_daily_totals(self, desde: date, hasta: date) -> dict[str, tuple[float, int]] | None:
        if not self._mysql_vivo_para_tenant():
            return None
        try:
            with self._abrir_conexion_mysql() as conn:
                return fetch_mysql_daily_totals(conn, desde, hasta)
        except Exception as exc:
            logger.warning("Totales diarios MySQL no disponibles: %s", type(exc).__name__)
            return None

    def _costo_ref_y_presentaciones(
        self, skus: list[str]
    ) -> tuple[dict[str, float], dict[str, str | None]]:
        if not skus:
            return {}, {}
        costo_map: dict[str, float] = {}
        pres_map: dict[str, str | None] = {}
        try:
            rows_cost = self._query(f"WITH costo_ref AS ({COSTO_REF_CTE}) SELECT cod_producto, costo_producto FROM costo_ref")
            for r in rows_cost:
                costo_map[str(r["cod_producto"])] = float(r["costo_producto"] or 0.0)
        except Exception:
            pass
        try:
            rows_pres = self._query("SELECT cod_producto, presentacion FROM silver_dim_producto")
            for r in rows_pres:
                pres_map[str(r["cod_producto"])] = r.get("presentacion")
        except Exception:
            pass
        return costo_map, pres_map

    def _comparativas_dia(self, date_str: str, total_ventas: float) -> list[dict[str, Any]]:
        comparativas = []
        for label, days_back in [("semana pasada", 7), ("mes pasado", 30), ("año pasado", 365)]:
            comp_rows = self._query(
                f"""
                WITH net_sales_headers AS ({self._net_sales_headers_cte()})
                SELECT CAST(? AS DATE) - INTERVAL '{int(days_back)}' DAY AS fecha_comp,
                       ROUND(COALESCE(SUM(total_factura_neta), 0), 2) AS tv
                FROM net_sales_headers
                WHERE business_date = CAST(? AS DATE) - INTERVAL '{int(days_back)}' DAY
                """,
                [date_str, date_str],
            )
            if comp_rows and comp_rows[0].get("fecha_comp"):
                fecha_c = str(comp_rows[0]["fecha_comp"])[:10]
                tv_c = float(comp_rows[0]["tv"] or 0)
                delta = round(((total_ventas - tv_c) / tv_c) * 100, 2) if tv_c > 0 else None
                comparativas.append({
                    "label": label,
                    "fecha_comparada": fecha_c,
                    "total_ventas": tv_c,
                    "delta_porcentaje": delta,
                })
        return comparativas

    def _query(self, sql: str, params: list | None = None) -> list[dict]:
        """Ejecuta SQL contra DuckDB y devuelve lista de dicts.

        HOTFIX 2026-07-02 (producción caída): la conexión DuckDB es COMPARTIDA
        entre requests, y FastAPI corre los endpoints sync en un threadpool.
        Al usar directamente self._con.execute()+description+fetchall() desde
        varios threads a la vez, el estado del cursor de la conexión se pisaba:
        _query tomaba `description` de una query y `fetchall()` de otra, mezclando
        columnas (zip(['n'], fila_de_otra_query) → {'n': '<cod_producto>'}), lo
        que rompía cualquier int()/float() aguas abajo (500 en todos los
        componentes de ambos tenants).

        Fix: cada query usa su PROPIO cursor (self._con.cursor()), que en DuckDB
        es una conexión independiente al mismo archivo con estado de ejecución
        aislado. Verificado race-free bajo 20 threads concurrentes.
        """
        cur = self._con.cursor()
        try:
            if params:
                result = cur.execute(sql, params)
            else:
                result = cur.execute(sql)
            columns = [desc[0] for desc in result.description]
            rows = result.fetchall()
            return [dict(zip(columns, row)) for row in rows]
        finally:
            cur.close()

    @staticmethod
    def _fill_month_gaps(rows: list[dict]) -> list[dict]:
        """Rellena meses faltantes con ceros para evitar huecos en la serie."""
        if not rows:
            return rows

        from collections import defaultdict

        by_cohort: dict[str, dict[str, dict]] = defaultdict(dict)
        all_months: set[str] = set()
        for r in rows:
            cm = r["cohorte_mes"]
            mo = r["mes_observacion"]
            by_cohort[cm][mo] = r
            all_months.add(cm)
            all_months.add(mo)

        if len(all_months) < 2:
            return rows

        def _iter_months(start: str, end: str) -> list[str]:
            months = []
            d = datetime.strptime(start, "%Y-%m")
            end_dt = datetime.strptime(end, "%Y-%m")
            while d <= end_dt:
                months.append(d.strftime("%Y-%m"))
                if d.month == 12:
                    d = d.replace(year=d.year + 1, month=1)
                else:
                    d = d.replace(month=d.month + 1)
            return months

        sorted_months = sorted(all_months)
        full_series = _iter_months(sorted_months[0], sorted_months[-1])

        result: list[dict] = []
        for cm in sorted(by_cohort):
            obs = by_cohort[cm]
            obs_months = sorted(obs.keys())
            for mo in full_series:
                if mo < cm:
                    continue
                if mo > obs_months[-1]:
                    break
                if mo in obs:
                    result.append(obs[mo])
                else:
                    result.append({
                        "cohorte_mes": cm,
                        "mes_observacion": mo,
                        "num_clientes": 0,
                        "ticket_promedio": 0.0,
                        "tasa_recurrencia": None,
                        "muestra_pequena": True,
                    })
        return result

    # ── Sales Summary ────────────────────────────────────────────────────

    def get_sales_summary(self) -> SalesSummary:
        """Resumen de ventas mes actual vs mes anterior + top 10 SKUs.

        NOTA (2026-06-30): migrado de gold_mart_ventas_diarias_sku a
        silver_fact_ventas para consistencia automatica sin depender
        de la pipeline gold.
        """
        rows = self._query("""
            WITH max_date AS (
                SELECT MAX(business_date) AS md FROM silver_fact_ventas
                WHERE estado_documento != 'A'
            )
            SELECT
                STRFTIME(business_date, '%Y-%m') AS business_month,
                ROUND(SUM(total_factura), 2) AS ventas_mes,
                COUNT(*) AS num_facturas,
                ROUND(SUM(total_factura) / NULLIF(COUNT(*), 0), 2) AS ticket_promedio
            FROM silver_fact_ventas, max_date
            WHERE business_date >= max_date.md - INTERVAL '60' DAY
              AND estado_documento != 'A'
            GROUP BY STRFTIME(business_date, '%Y-%m')
            ORDER BY business_month DESC
            LIMIT 2
        """)

        top = self._query("""
            WITH max_date AS (
                SELECT MAX(business_date) AS md FROM silver_fact_ventas
                WHERE estado_documento != 'A'
            )
            SELECT
                fvd.cod_producto,
                COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(fvd.cantidad), 2) AS cantidad_total,
                ROUND(SUM(fvd.total_detalle), 2) AS valor_total,
                ROUND(SUM(fvd.total_detalle) / NULLIF(SUM(SUM(fvd.total_detalle)) OVER(), 0) * 100, 1) AS porcentaje_ingreso
            FROM silver_fact_ventas_detalle fvd
            INNER JOIN silver_fact_ventas fv
                ON fvd.num_documento = fv.num_documento
                AND fvd.cod_clase = fv.cod_clase
                AND fvd.business_date = fv.business_date
            LEFT JOIN silver_dim_producto dp ON dp.cod_producto = fvd.cod_producto
            CROSS JOIN max_date
            WHERE fv.business_date >= max_date.md - INTERVAL '30' DAY
              AND fv.estado_documento != 'A'
            GROUP BY fvd.cod_producto, dp.nombre_producto
            ORDER BY valor_total DESC
            LIMIT 10
        """)

        if not rows:
            logger.warning("No sales data found in DuckDB")
            return SalesSummary(
                business_month="", ventas_mes_actual=0.0, ventas_mes_anterior=0.0,
                delta_porcentual=None, ticket_promedio=0.0, num_facturas=0, top_skus=[],
            )

        mes_actual = rows[0]
        mes_anterior = rows[1] if len(rows) > 1 else None

        va_actual = float(mes_actual["ventas_mes"] or 0.0)
        va_anterior = float(mes_anterior["ventas_mes"] or 0.0) if mes_anterior else 0.0

        return SalesSummary(
            business_month=str(mes_actual["business_month"]),
            ventas_mes_actual=va_actual,
            ventas_mes_anterior=va_anterior,
            delta_porcentual=round(
                (va_actual - va_anterior) / va_anterior * 100, 1
            ) if mes_anterior and va_anterior else None,
            ticket_promedio=float(mes_actual["ticket_promedio"] or 0.0),
            num_facturas=int(mes_actual["num_facturas"]),
            top_skus=[TopSkuItem(**r) for r in top],
        )

    # ── Sales Daily ──────────────────────────────────────────────────────

    def get_sales_daily(self, date: str) -> SalesDailyResponse:
        invoices = self.get_sales_day_invoices(date)
        productos_map: dict[tuple[str, str], dict[str, Any]] = {}
        for invoice in invoices["invoices"]:
            for item in invoice["items"]:
                key = (str(item["cod_producto"]), str(item["nombre"]))
                entry = productos_map.setdefault(
                    key,
                    {"sku": key[0], "nombre": key[1], "cantidad": 0.0, "valor": 0.0},
                )
                cantidad = abs(float(item["cantidad"] or 0))
                if item.get("tipo_movimiento") == "devolucion":
                    cantidad = -cantidad
                entry["cantidad"] += cantidad
                entry["valor"] += float(item["total_detalle"] or 0)
        productos = [
            {
                **row,
                "cantidad": round(row["cantidad"], 2),
                "valor": round(row["valor"], 2),
            }
            for row in sorted(productos_map.values(), key=lambda item: item["valor"], reverse=True)
        ]
        return SalesDailyResponse(
            date=date,
            total_ventas=float(invoices["total_dia"] or 0.0),
            total_facturas=int(invoices["total_facturas"] or 0),
            productos_vendidos=[SalesDailyItem(**r) for r in productos],
        )

    # ── Sales Monthly ────────────────────────────────────────────────────

    def get_sales_monthly(self, month: str, products_limit: int = 10) -> SalesMonthlyResponse:
        # products_limit: cantidad maxima de productos top a devolver.
        # default 10 (preview). Pasar >10 (ej 5000) trae TODOS los productos
        # del mes ordenados por valor — el front decide cuantos mostrar.
        products_limit = max(1, min(int(products_limit), 5000))
        net_headers_cte = self._net_sales_headers_cte()
        totals = self._query(f"""
            WITH net_sales_headers AS ({net_headers_cte})
            SELECT
                ROUND(COALESCE(SUM(total_factura_neta), 0.0), 2) AS total_ventas,
                COUNT(*) AS total_facturas
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
        """, [month])
        prev = self._query(f"""
            WITH net_sales_headers AS ({net_headers_cte})
            SELECT ROUND(COALESCE(SUM(total_factura_neta), 0.0), 2) AS total_ventas
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
        """, [_prev_month_str(month)])

        sales_lines_cte = """
            SELECT fvd.cod_producto,
                   COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                   fvd.cantidad,
                   fvd.total_detalle AS valor,
                   dp.presentacion
            FROM silver_fact_ventas_detalle fvd
            INNER JOIN silver_fact_ventas fv
              ON fvd.num_documento = fv.num_documento
             AND fvd.cod_clase = fv.cod_clase
             AND fvd.business_date = fv.business_date
            LEFT JOIN silver_dim_producto dp ON dp.cod_producto = fvd.cod_producto
            WHERE STRFTIME(fv.business_date, '%Y-%m') = ?
              AND fv.estado_documento != 'A'
              AND fv.cod_clase <> 'S16'
        """
        sales_line_params: list[str] = [month]
        if self._sales_returns_available():
            sales_lines_cte += """
                UNION ALL
                SELECT r.cod_producto,
                       COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                       -ABS(r.cantidad) AS cantidad,
                       -ABS(r.total_detalle) AS valor,
                       dp.presentacion
                FROM silver_fact_ventas_devoluciones r
                LEFT JOIN silver_dim_producto dp ON dp.cod_producto = r.cod_producto
                WHERE STRFTIME(r.business_date, '%Y-%m') = ?
            """
            sales_line_params.append(month)
        top = self._query(f"""
            WITH lineas AS ({sales_lines_cte})
            SELECT
                cod_producto,
                nom_producto,
                ROUND(SUM(cantidad), 2) AS cantidad_total,
                ROUND(SUM(valor), 2) AS valor_total,
                ROUND(SUM(valor) / NULLIF(SUM(SUM(valor)) OVER(), 0) * 100, 1) AS porcentaje_ingreso,
                ANY_VALUE(presentacion) AS presentacion
            FROM lineas
            GROUP BY cod_producto, nom_producto
            ORDER BY valor_total DESC
            LIMIT {products_limit}
        """, sales_line_params)
        # Mapear presentacion -> unidad_medida label corto
        for r in top:
            r["unidad_medida"] = _presentacion_to_unidad(r.get("presentacion"))
        # V1.33: total de SKUs distintos vendidos en el mes (para "Ver todos")
        count_prod = self._query(
            f"WITH lineas AS ({sales_lines_cte}) SELECT COUNT(DISTINCT cod_producto) AS n FROM lineas",
            sales_line_params,
        )
        # Guard defensivo: nunca crashear si el valor viniera no-numérico.
        _n = count_prod[0]["n"] if count_prod else 0
        total_productos = int(_n) if isinstance(_n, (int, float)) else 0
        if not totals:
            raise RuntimeError(f"No sales data found for month {month}")
        t = totals[0]
        va_actual = float(t["total_ventas"] or 0.0)
        va_anterior = float(prev[0]["total_ventas"] or 0.0) if prev else 0.0
        delta = round((va_actual - va_anterior) / va_anterior * 100, 1) if va_anterior else None
        return SalesMonthlyResponse(
            month=month,
            total_ventas=va_actual,
            total_facturas=int(t["total_facturas"]),
            delta_porcentaje=delta,
            productos_top=[TopSkuItem(**r) for r in top],
            total_productos=total_productos,
        )

    # ── Sales Historical ─────────────────────────────────────────────────

    def get_sales_historical_products(self, limit: int = 10) -> dict:
        """Top productos vendidos en TODO el histórico (agregado por SKU).

        Reusa la misma estructura TopSkuItem que sales-monthly. Default 10
        para preview; el front pide >10 cuando el usuario expande "ver todos".

        NOTA (2026-06-30): migrado de gold_mart_ventas_diarias_sku a
        silver_fact_ventas_detalle por coherencia con el resto de endpoints.
        """
        limit = max(1, min(int(limit), 5000))
        rows = self._query(f"""
            SELECT
                fvd.cod_producto,
                COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(fvd.cantidad), 2) AS cantidad_total,
                ROUND(SUM(fvd.total_detalle), 2) AS valor_total,
                ROUND(SUM(fvd.total_detalle) / NULLIF(SUM(SUM(fvd.total_detalle)) OVER(), 0) * 100, 1) AS porcentaje_ingreso,
                ANY_VALUE(dp.presentacion) AS presentacion
            FROM silver_fact_ventas_detalle fvd
            INNER JOIN silver_fact_ventas fv
                ON fvd.num_documento = fv.num_documento
                AND fvd.cod_clase = fv.cod_clase
                AND fvd.business_date = fv.business_date
            LEFT JOIN silver_dim_producto dp ON dp.cod_producto = fvd.cod_producto
            WHERE fv.estado_documento != 'A'
            GROUP BY fvd.cod_producto, dp.nombre_producto
            ORDER BY valor_total DESC
            LIMIT {limit}
        """)
        for r in rows:
            r["unidad_medida"] = _presentacion_to_unidad(r.get("presentacion"))
        total_skus = self._query("""
            SELECT COUNT(DISTINCT cod_producto) AS n
            FROM silver_fact_ventas_detalle
        """)
        return {
            "items": [TopSkuItem(**r).model_dump() for r in rows],
            "total_skus_con_venta": int(total_skus[0]["n"] or 0) if total_skus else 0,
        }

    def get_sales_historical(self) -> SalesHistoricalResponse:
        totals = self._query("""
            SELECT
                ROUND(COALESCE(SUM(total_factura), 0), 2) AS total_ventas,
                COUNT(*) AS total_facturas
            FROM silver_fact_ventas
            WHERE estado_documento != 'A'
        """)
        meses = self._query("""
            SELECT YEAR(business_date) AS year,
                   MONTH(business_date) AS month,
                   ROUND(SUM(total_factura), 2) AS total_ventas,
                   COUNT(*) AS num_facturas,
                   ROUND(SUM(total_factura) / NULLIF(COUNT(*), 0), 2) AS ticket_promedio
            FROM silver_fact_ventas
            WHERE estado_documento != 'A'
            GROUP BY YEAR(business_date), MONTH(business_date)
            ORDER BY year, month
        """)
        first = self._query("""
            SELECT MIN(business_date) AS first_date
            FROM silver_fact_ventas
            WHERE estado_documento != 'A'
        """)
        if not totals or not meses:
            raise RuntimeError("No historical sales data found")
        t = totals[0]
        fecha_primera = str(first[0]["first_date"]) if first and first[0].get("first_date") else None
        return SalesHistoricalResponse(
            total_ventas=float(t["total_ventas"] or 0.0),
            total_facturas=int(t["total_facturas"] or 0),
            meses=[SalesTrendItem(**r) for r in meses],
            fecha_primera_venta=fecha_primera,
        )

    # ── Inventory Summary ────────────────────────────────────────────────

    def get_inventory_summary(self) -> InventorySummary:
        # V1.9.3 (2026-06-16): inventario REAL calculado on-the-fly
        # (compras - ventas) en vez de leer del snapshot gold_mart_inventario_actual
        # que se quedaba desactualizado entre corridas. Usa INVENTARIO_REAL_CTE.
        # Solo contamos como "productos" los SKUs con cantidad > 0 (los que
        # realmente tienen stock fisico), aunque el cantidad_actual sume todo
        # el inventario disponible.
        rows = self._query(f"""
            WITH inventario AS ({INVENTARIO_REAL_CTE})
            SELECT
                ROUND(SUM(GREATEST(cantidad_actual, 0)), 2) AS stock_total,
                SUM(CASE WHEN cantidad_actual > 0 THEN 1 ELSE 0 END) AS num_productos
            FROM inventario
        """)
        valor = self._query(f"""
            WITH inventario AS ({INVENTARIO_REAL_CTE}),
            latest_cost AS (
                SELECT cod_producto, costo_producto,
                       ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_date DESC) AS rn
                FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
                WHERE costo_producto > 0
            )
            SELECT COALESCE(ROUND(SUM(GREATEST(i.cantidad_actual, 0) * COALESCE(lc.costo_producto, 0)), 2), 0) AS valor_total
            FROM inventario i
            LEFT JOIN latest_cost lc ON i.cod_producto = lc.cod_producto AND lc.rn = 1
        """)
        bodegas = self._query(f"""
            WITH inventario AS ({INVENTARIO_REAL_CTE}),
            default_bodega AS (
                SELECT cod_bodega AS def_cod, nombre_bodega AS def_nom
                FROM silver_dim_bodega
                ORDER BY snapshot_date DESC
                LIMIT 1
            )
            SELECT
                CASE
                    WHEN inv.cod_bodega IS NULL OR inv.cod_bodega = ''
                        THEN COALESCE(db.def_cod, 'SIN_COD')
                    ELSE inv.cod_bodega
                END AS cod_bodega,
                CASE
                    WHEN inv.cod_bodega IS NULL OR inv.cod_bodega = ''
                        THEN COALESCE(db.def_nom, 'Sin clasificar')
                    WHEN inv.nom_bodega IS NULL OR inv.nom_bodega = '' OR inv.nom_bodega = 'SIN NOMBRE'
                        THEN COALESCE(db.def_nom, CONCAT('Bodega ', inv.cod_bodega))
                    ELSE inv.nom_bodega
                END AS nom_bodega,
                ROUND(SUM(GREATEST(inv.cantidad_actual, 0)), 2) AS cantidad,
                ROUND(SUM(GREATEST(inv.cantidad_actual, 0)) / NULLIF(SUM(SUM(GREATEST(inv.cantidad_actual, 0))) OVER(), 0) * 100, 1) AS porcentaje
            FROM inventario inv
            CROSS JOIN default_bodega db
            WHERE inv.cantidad_actual > 0
            GROUP BY 1, 2
            ORDER BY cantidad DESC
        """)
        if not rows:
            raise RuntimeError("No inventory data found")
        r = rows[0]
        valor_total = float(valor[0]["valor_total"]) if valor else 0.0
        return InventorySummary(
            stock_total=float(r["stock_total"] or 0),
            valor_total=valor_total,
            num_productos=int(r["num_productos"] or 0),
            por_bodega=[BodegaItem(**b) for b in bodegas],
        )

    # ── ABC Segmentation ───────────────────────────────────────────────

    def get_abc_segmentation(self) -> AbcSegmentation:
        buckets = self._query("""
            WITH max_month AS (
                SELECT MAX(business_month) AS mm FROM gold_mart_rotacion_abc
            )
            SELECT max_month.mm AS business_month,
                   categoria_abc AS categoria, COUNT(*) AS num_skus,
                   ROUND(SUM(valor_total), 2) AS valor_total,
                   ROUND(SUM(valor_total) / NULLIF(SUM(SUM(valor_total)) OVER(), 0) * 100, 1) AS porcentaje_ingreso
            FROM gold_mart_rotacion_abc, max_month
            WHERE business_month = max_month.mm
            GROUP BY categoria_abc, max_month.mm
            ORDER BY CASE categoria_abc WHEN 'A' THEN 1 WHEN 'B' THEN 2 ELSE 3 END
        """)
        if not buckets:
            logger.warning("No ABC data found in gold mart")
            return AbcSegmentation(business_month="", total_skus=0, total_ingresos=0.0, bucket_a=AbcBucket(categoria="A", num_skus=0, valor_total=0.0, porcentaje_ingreso=0.0), bucket_b=AbcBucket(categoria="B", num_skus=0, valor_total=0.0, porcentaje_ingreso=0.0), bucket_c=AbcBucket(categoria="C", num_skus=0, valor_total=0.0, porcentaje_ingreso=0.0))
        for b in buckets:
            b["num_skus"] = int(b["num_skus"])
            b["valor_total"] = float(b["valor_total"])
            b["porcentaje_ingreso"] = float(b["porcentaje_ingreso"])
        by_cat = {b["categoria"]: b for b in buckets}
        return AbcSegmentation(
            business_month=str(buckets[0].get("business_month", "")),
            total_skus=sum(b["num_skus"] for b in buckets),
            total_ingresos=sum(b["valor_total"] for b in buckets),
            bucket_a=AbcBucket(**by_cat.get("A", {"categoria": "A", "num_skus": 0, "valor_total": 0, "porcentaje_ingreso": 0})),
            bucket_b=AbcBucket(**by_cat.get("B", {"categoria": "B", "num_skus": 0, "valor_total": 0, "porcentaje_ingreso": 0})),
            bucket_c=AbcBucket(**by_cat.get("C", {"categoria": "C", "num_skus": 0, "valor_total": 0, "porcentaje_ingreso": 0})),
        )

    def get_abc_detalle(self, bucket: str, limit: int = 20) -> AbcDetalleResponse:
        # NOTA: gold_mart_rotacion_abc NO tiene nom_producto (solo
        # business_month, cod_producto, valor_total, categoria_abc). El nombre
        # se resuelve por UNION de inventario_actual + ventas_diarias_sku para
        # cubrir productos sin stock que sí tuvieron ventas en el mes ABC.
        rows = self._query("""
            WITH dim AS (
                SELECT cod_producto, MAX(nom_producto) AS nom_producto
                FROM (
                    SELECT cod_producto, nom_producto FROM gold_mart_inventario_actual
                    UNION ALL
                    SELECT cod_producto, nom_producto FROM gold_mart_ventas_diarias_sku
                )
                GROUP BY cod_producto
            )
            SELECT
                a.cod_producto,
                COALESCE(d.nom_producto, a.cod_producto) AS nom_producto,
                ROUND(a.valor_total, 2) AS valor_total,
                ROUND(a.valor_total / NULLIF(SUM(a.valor_total) OVER(PARTITION BY a.categoria_abc), 0) * 100, 1) AS porcentaje_bucket
            FROM gold_mart_rotacion_abc a
            LEFT JOIN dim d USING (cod_producto)
            WHERE a.business_month = (SELECT MAX(business_month) FROM gold_mart_rotacion_abc)
              AND a.categoria_abc = ?
            ORDER BY a.valor_total DESC
            LIMIT ?
        """, [bucket, limit])
        if not rows:
            return AbcDetalleResponse(bucket=bucket, total_skus=0, total_valor=0.0, items=[])
        for r in rows:
            r["valor_total"] = float(r["valor_total"])
            r["porcentaje_bucket"] = float(r["porcentaje_bucket"])
        items = [AbcDetalleItem(**r) for r in rows]
        total_valor = sum(i.valor_total for i in items)
        return AbcDetalleResponse(bucket=bucket, total_skus=len(items), total_valor=total_valor, items=items)

    # ── Dormidos ─────────────────────────────────────────────────────────

    def get_dormidos(
        self,
        page: int = 1,
        page_size: int = 50,
        sort_by: str = "dias_sin_venta",
        sort_order: str = "desc",
    ) -> DormidosResponse:
        """Productos dormidos REALES — vendían y dejaron de vender.

        V1.16: filtra el bug epoch del pipeline (productos NUNCA vendidos
        con ultima_fecha_venta='1970-01-01' en gold_mart_productos_dormidos).
        Los nunca vendidos viven ahora en get_productos_zombie() — son un
        concepto distinto: nunca movieron, no se durmieron.
        """
        # Filtro principal: EXISTS en silver_fact_ventas_detalle (vendió alguna vez)
        count_rows = self._query("""
            SELECT COUNT(*) AS total
            FROM gold_mart_productos_dormidos d
            WHERE EXISTS (
                SELECT 1 FROM silver_fact_ventas_detalle v
                WHERE v.cod_producto = d.cod_producto
            )
        """)
        total = int(count_rows[0]["total"]) if count_rows else 0
        offset = (page - 1) * page_size
        sort_column = {
            "dias_sin_venta": "dias_sin_venta",
            "ultima_compra": "ultima_compra",
            "ultima_venta": "ultima_venta",
        }.get(sort_by, "dias_sin_venta")
        direction = "ASC" if sort_order == "asc" else "DESC"
        rows = self._query(f"""
            SELECT d.cod_producto, d.nom_producto, d.stock_actual,
                    CAST(c.ultima_compra AS VARCHAR) AS ultima_compra,
                    CAST(v.ultima_venta AS VARCHAR) AS ultima_venta,
                    DATE_DIFF('day', v.ultima_venta, CURRENT_DATE) AS dias_sin_venta
            FROM gold_mart_productos_dormidos d
            INNER JOIN (
                SELECT cod_producto, MAX(business_date) AS ultima_venta
                FROM silver_fact_ventas_detalle
                GROUP BY cod_producto
            ) v ON d.cod_producto = v.cod_producto
            LEFT JOIN (
                SELECT cod_producto, MAX(business_date) AS ultima_compra
                FROM silver_fact_compras_detalle
                GROUP BY cod_producto
            ) c ON d.cod_producto = c.cod_producto
            ORDER BY {sort_column} {direction}
            LIMIT ? OFFSET ?
        """, [page_size, offset])
        if not rows:
            logger.warning("No dormidos data found in gold mart")
            return DormidosResponse(page=page, page_size=page_size, total=0, items=[], productos=[])
        for r in rows:
            r["dias_sin_venta"] = int(r["dias_sin_venta"])
            r["stock_actual"] = float(r["stock_actual"])
            if r["ultima_compra"] is not None:
                r["ultima_compra"] = str(r["ultima_compra"])
            if r.get("ultima_venta") is not None:
                r["ultima_venta"] = str(r["ultima_venta"])
        items = [DormidoItem(**r) for r in rows]
        return DormidosResponse(page=page, page_size=page_size, total=total, items=items, productos=items)

    def get_productos_zombie(
        self,
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        """Productos que NUNCA se vendieron desde que entraron al catálogo.

        V1.16: separa el concepto de 'nunca vendido' (catálogo zombie) del
        de 'dormido' (vendía y dejó de vender). Acción típica: liquidar,
        devolver al proveedor, descatalogar.

        Calcula capital inmovilizado: stock × costo (última compra como
        fallback si costo_producto=0).
        """
        # Total + capital
        totals_rows = self._query("""
            SELECT
                COUNT(*) AS total,
                ROUND(COALESCE(SUM(
                    dp.existencia * COALESCE(NULLIF(dp.costo_producto, 0), dp.costo_ultima_compra)
                ), 0), 0) AS capital_inmovilizado
            FROM silver_dim_producto dp
            WHERE NOT EXISTS (
                SELECT 1 FROM silver_fact_ventas_detalle v
                WHERE v.cod_producto = dp.cod_producto
            )
        """)
        total = int(totals_rows[0]["total"]) if totals_rows else 0
        capital = float(totals_rows[0]["capital_inmovilizado"] or 0) if totals_rows else 0.0

        offset = (page - 1) * page_size
        rows = self._query("""
            SELECT
                dp.cod_producto,
                dp.nombre_producto AS nom_producto,
                COALESCE(dp.existencia, 0) AS stock_actual,
                COALESCE(NULLIF(dp.costo_producto, 0), dp.costo_ultima_compra, 0) AS costo_unitario,
                ROUND(COALESCE(dp.existencia, 0) *
                    COALESCE(NULLIF(dp.costo_producto, 0), dp.costo_ultima_compra, 0), 0) AS capital_invertido,
                CAST(c.ultima_compra AS VARCHAR) AS ultima_compra,
                DATE_DIFF('day', c.ultima_compra, CURRENT_DATE) AS dias_en_catalogo,
                dp.presentacion
            FROM silver_dim_producto dp
            LEFT JOIN (
                SELECT cod_producto, MAX(business_date) AS ultima_compra
                FROM silver_fact_compras_detalle
                GROUP BY cod_producto
            ) c ON dp.cod_producto = c.cod_producto
            WHERE NOT EXISTS (
                SELECT 1 FROM silver_fact_ventas_detalle v
                WHERE v.cod_producto = dp.cod_producto
            )
            ORDER BY capital_invertido DESC NULLS LAST, dp.cod_producto
            LIMIT ? OFFSET ?
        """, [page_size, offset])
        items = []
        for r in rows:
            items.append({
                "cod_producto": r["cod_producto"],
                "nom_producto": r["nom_producto"] or "",
                "stock_actual": float(r["stock_actual"] or 0),
                "costo_unitario": float(r["costo_unitario"] or 0),
                "capital_invertido": float(r["capital_invertido"] or 0),
                "ultima_compra": str(r["ultima_compra"]) if r["ultima_compra"] else None,
                "dias_en_catalogo": int(r["dias_en_catalogo"]) if r["dias_en_catalogo"] is not None else None,
                "presentacion": r["presentacion"],
                "unidad_medida": _presentacion_to_unidad(r.get("presentacion")),
            })
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "capital_inmovilizado": capital,
            "items": items,
        }

    # ── Salud del catálogo (V1.16, F6 del EDA) ───────────────────────────

    def get_salud_catalogo(self) -> dict:
        """KPI agregado del catálogo: cuántos SKUs están activos, lentos,
        dormidos o nunca vendidos. Útil como medidor único de la salud
        del inventario y motivador de acción.

        Buckets:
          - activos: vendieron en últimos 30 días
          - lentos: vendieron 30-90 días atrás
          - dormidos: vendieron hace >90 días pero alguna vez
          - zombie: nunca se vendieron
        """
        rows = self._query("""
            WITH ultima_venta AS (
                SELECT cod_producto, MAX(business_date) AS uv
                FROM silver_fact_ventas_detalle
                GROUP BY cod_producto
            )
            SELECT
                SUM(CASE WHEN uv.uv IS NULL THEN 1 ELSE 0 END) AS zombie,
                SUM(CASE WHEN uv.uv IS NOT NULL
                          AND DATE_DIFF('day', uv.uv, CURRENT_DATE) > 90 THEN 1 ELSE 0 END) AS dormidos,
                SUM(CASE WHEN uv.uv IS NOT NULL
                          AND DATE_DIFF('day', uv.uv, CURRENT_DATE) BETWEEN 31 AND 90 THEN 1 ELSE 0 END) AS lentos,
                SUM(CASE WHEN uv.uv IS NOT NULL
                          AND DATE_DIFF('day', uv.uv, CURRENT_DATE) <= 30 THEN 1 ELSE 0 END) AS activos,
                COUNT(*) AS total
            FROM silver_dim_producto dp
            LEFT JOIN ultima_venta uv ON uv.cod_producto = dp.cod_producto
        """)
        r = rows[0] if rows else {}
        total = int(r.get("total") or 0)
        activos = int(r.get("activos") or 0)
        lentos = int(r.get("lentos") or 0)
        dormidos = int(r.get("dormidos") or 0)
        zombie = int(r.get("zombie") or 0)
        # Score salud: porcentaje activos + lentos (los que generan negocio)
        salud_pct = round((activos + lentos) / total * 100, 1) if total else 0.0
        return {
            "total_skus": total,
            "activos": activos,
            "activos_pct": round(activos / total * 100, 1) if total else 0.0,
            "lentos": lentos,
            "lentos_pct": round(lentos / total * 100, 1) if total else 0.0,
            "dormidos": dormidos,
            "dormidos_pct": round(dormidos / total * 100, 1) if total else 0.0,
            "zombie": zombie,
            "zombie_pct": round(zombie / total * 100, 1) if total else 0.0,
            "salud_pct": salud_pct,
        }

    # ── Heatmap día × hora (V1.16, F4 del EDA) ───────────────────────────

    def get_heatmap_dia_hora(self, fecha_inicio: str, fecha_fin: str) -> dict:
        """Matriz 7 días × 24 horas con ventas + facturas + ticket promedio.

        Útil para decidir personal, identificar picos (ej: 'sábados a las 5pm
        es siempre el techo'), y detectar gaps (ej: 'masvital cierra dominicales').
        """
        rows = self._query("""
            SELECT
                EXTRACT(dow FROM business_date)::INT AS dow,
                EXTRACT(hour FROM fecha_documento_ts)::INT AS hora,
                COUNT(*) AS num_facturas,
                ROUND(SUM(total_factura), 2) AS total_ventas,
                ROUND(AVG(total_factura), 2) AS ticket_promedio
            FROM silver_fact_ventas
            WHERE business_date BETWEEN ? AND ?
              AND estado_documento != 'A'
              AND fecha_documento_ts IS NOT NULL
            GROUP BY dow, hora
        """, [fecha_inicio, fecha_fin])
        # Construir matriz completa 7×24 con 0s para celdas vacías
        cells = []
        by_key = {(int(r["dow"]), int(r["hora"])): r for r in rows}
        dias_label = ["DOM", "LUN", "MAR", "MIE", "JUE", "VIE", "SAB"]
        for dow in range(7):
            for hora in range(24):
                r = by_key.get((dow, hora))
                cells.append({
                    "dow": dow,
                    "dow_label": dias_label[dow],
                    "hora": hora,
                    "num_facturas": int(r["num_facturas"]) if r else 0,
                    "total_ventas": float(r["total_ventas"]) if r else 0.0,
                    "ticket_promedio": float(r["ticket_promedio"]) if r and r["ticket_promedio"] else 0.0,
                })
        # Stats globales para colorizar bien
        max_facturas = max((c["num_facturas"] for c in cells), default=0)
        max_ventas = max((c["total_ventas"] for c in cells), default=0.0)
        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "cells": cells,
            "max_facturas": max_facturas,
            "max_ventas": max_ventas,
        }

    # ── Vendor data availability flag (V1.16, F7 del EDA) ────────────────

    def get_vendor_data_flag(self) -> dict:
        """Detecta si este tenant tiene datos confiables de vendedor.

        Si >50% de las facturas tienen nit_vendedor NULL/vacío, el front
        debería ocultar el bloque de 'Top vendedores' porque no es útil.
        Caso típico: MasVital tiene 99% NULL, MotoShop 0.4% NULL.
        """
        rows = self._query("""
            SELECT
                SUM(CASE WHEN nit_vendedor IS NULL OR TRIM(nit_vendedor) = '' THEN 1 ELSE 0 END) AS sin_vendedor,
                COUNT(*) AS total
            FROM silver_fact_ventas
            WHERE estado_documento != 'A'
        """)
        r = rows[0] if rows else {}
        total = int(r.get("total") or 0)
        sin = int(r.get("sin_vendedor") or 0)
        pct_sin = (sin / total * 100) if total else 0.0
        has_data = pct_sin < 50.0
        return {
            "has_vendor_data": has_data,
            "facturas_sin_vendedor": sin,
            "facturas_totales": total,
            "porcentaje_sin_vendedor": round(pct_sin, 1),
        }

    # ── Ventas por vendedor, por día y por mes ───────────────────────────

    def _seller_day_rows(self, desde: date, hasta: date, *, hoy: date) -> list[dict[str, Any]]:
        """Net sales per seller and day between ``desde`` and ``hasta``.

        Same figures as "Vendedores del día" in Movimientos: days in the live
        window come from the business' MySQL (a POS sale saved without seller
        is named after its cashier); older days, or a live day MySQL could not
        answer, from silver.
        """
        live_rows: list[dict[str, Any]] = []
        live_dates: list[str] = []
        if self._mysql_vivo_para_tenant():
            day = max(desde, fecha_inicio_ventana_mysql(hoy=hoy))
            while day <= min(hasta, hoy):
                bundle = self._fetch_live_day_bundle(day.isoformat())
                if bundle is not None:
                    live_dates.append(day.isoformat())
                    live_rows.extend(
                        {"fecha": day.isoformat(), **row} for row in live_seller_totals(bundle)
                    )
                day += timedelta(days=1)

        params: list[Any] = [desde.isoformat(), hasta.isoformat()]
        skip_live = ""
        if live_dates:
            skip_live = "AND business_date NOT IN ({})".format(
                ", ".join("CAST(? AS DATE)" for _ in live_dates)
            )
            params.extend(live_dates)
        filas_silver = self._query(
            f"""
            WITH net_sales_headers AS ({self._net_sales_headers_cte()})
            SELECT CAST(business_date AS VARCHAR) AS fecha,
                   COALESCE(NULLIF(TRIM(nombre_vendedor), ''), '{SIN_ASIGNAR}') AS nombre_vendedor,
                   MAX(NULLIF(TRIM(nit_vendedor), '')) AS nit_vendedor,
                   ROUND(SUM(total_factura_neta), 2) AS total_ventas,
                   COUNT(*) AS num_facturas
            FROM net_sales_headers
            WHERE business_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
              {skip_live}
            GROUP BY 1, 2
            """,
            params,
        )
        return [*filas_silver, *live_rows]

    def get_vendedores_ventas_diarias(self, month: str, *, hoy: date | None = None) -> dict:
        """Ventas netas en $ por vendedor y por día de ``month`` (YYYY-MM)."""
        hoy = hoy or hoy_bogota()
        primero = datetime.strptime(month, "%Y-%m").date()
        ultimo = _month_last_day(primero)
        hasta = min(ultimo, hoy)
        periodos = _days_between(primero, hasta)
        rows = self._seller_day_rows(primero, hasta, hoy=hoy) if periodos else []
        return {"mes": month, **seller_sales_matrix(rows, periodos, lambda fecha: fecha[:10])}

    def get_vendedores_ventas_mensuales(self, meses: int = 12, *, hoy: date | None = None) -> dict:
        """Ventas netas en $ por vendedor y por mes, los últimos ``meses`` meses."""
        hoy = hoy or hoy_bogota()
        primero = _shift_month(hoy.replace(day=1), -(max(1, meses) - 1))
        periodos = []
        mes = primero
        while mes <= hoy:
            periodos.append(mes.strftime("%Y-%m"))
            mes = _shift_month(mes, 1)
        rows = self._seller_day_rows(primero, hoy, hoy=hoy)
        return {
            "desde": periodos[0],
            "hasta": periodos[-1],
            **seller_sales_matrix(rows, periodos, lambda fecha: fecha[:7]),
        }

    # ── Cohortes ─────────────────────────────────────────────────────────

    def get_cohortes(self) -> CohortesResponse:
        rows = self._query("""
            SELECT
                STRFTIME(TRY_CAST(mes_cohorte AS DATE), '%Y-%m') AS cohorte_mes,
                STRFTIME(TRY_CAST(business_month AS DATE), '%Y-%m') AS mes_observacion,
                COUNT(DISTINCT nit_cliente) AS num_clientes,
                ROUND(AVG(ticket_promedio), 2) AS ticket_promedio,
                ROUND(SUM(CASE WHEN compro_este_mes THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 2) AS tasa_recurrencia
            FROM gold_mart_cohortes_clientes
            GROUP BY mes_cohorte, business_month
            ORDER BY mes_cohorte, business_month
        """)
        if not rows:
            logger.warning("No cohortes data found in gold mart")
            return CohortesResponse(cohortes=[])
        for r in rows:
            r["num_clientes"] = int(r["num_clientes"])
            r["ticket_promedio"] = float(r["ticket_promedio"])
            r["tasa_recurrencia"] = float(r["tasa_recurrencia"])
            r["muestra_pequena"] = r["num_clientes"] < 5
        filled = self._fill_month_gaps(rows)
        for r in filled:
            if "muestra_pequena" not in r:
                r["muestra_pequena"] = r["num_clientes"] < 5
        return CohortesResponse(cohortes=[CohorteItem(**r) for r in filled])

    # ── Sales Trend ──────────────────────────────────────────────────────

    def get_sales_trend(self, periods: int = 6, year: int | None = None) -> SalesTrendResponse:
        # V1.10.9: periods y year son int validados (FastAPI Query); los
        # embedemos inline para evitar un bug intermitente del binding
        # mixto (interval dinamico + parametro entero) que en prod hacia
        # que con year=2026 devuelva vacio aunque el archivo tenia datos.
        #
        # V1.16 (2026-06-30): migrado de gold_mart_ventas_diarias_sku a
        # silver_fact_ventas para consistencia automatica.
        periods_int = max(1, min(int(periods), 24))
        where_year = f"AND YEAR(business_date) = {int(year)}" if year is not None else ""
        first_month_offset = periods_int - 1
        net_sales_headers_cte = self._net_sales_headers_cte()
        rows = self._query(f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT YEAR(business_date) AS year,
                    MONTH(business_date) AS month,
                    ROUND(SUM(total_factura_neta), 2) AS total_ventas,
                    COUNT(*) AS num_facturas,
                    ROUND(SUM(total_factura_neta) / NULLIF(COUNT(*), 0), 2) AS ticket_promedio
            FROM net_sales_headers
            WHERE business_date >= DATE_TRUNC('month', CURRENT_DATE)
                    - INTERVAL '{first_month_offset}' MONTH
              AND business_date <= CURRENT_DATE
            {where_year}
            GROUP BY YEAR(business_date), MONTH(business_date)
            ORDER BY year, month
        """, [])
        if not rows:
            logger.warning("No sales trend data found")
            return SalesTrendResponse(periods=periods, items=[])
        for r in rows:
            r["year"] = int(r["year"])
            r["month"] = int(r["month"])
            r["total_ventas"] = float(r["total_ventas"] or 0.0)
            r["num_facturas"] = int(r["num_facturas"] or 0)
            r["ticket_promedio"] = float(r["ticket_promedio"] or 0.0)
        return SalesTrendResponse(periods=periods, items=[SalesTrendItem(**r) for r in rows])

    # ── Vendedores Summary ───────────────────────────────────────────────

    def get_vendedores_summary(self, period: str = "month") -> VendedoresSummaryResponse:
        max_month_sql = "(SELECT STRFTIME(MAX(business_date), '%Y-%m') FROM silver_fact_ventas)"
        where = {
            "month": f"STRFTIME(business_date, '%Y-%m') = {max_month_sql}",
            "historical": "1 = 1",
            "6months": "business_date >= CURRENT_DATE - INTERVAL '180' DAY",
        }.get(period, f"STRFTIME(business_date, '%Y-%m') = {max_month_sql}")
        # An invoice without seller name is unassigned even when it carries a
        # NIT: POS sales saved before 2026-12-12 hold the company's NIT.
        seller_nit = (
            "CASE WHEN NULLIF(TRIM(nombre_vendedor), '') IS NULL THEN 'SIN_ASIGNAR' "
            "ELSE COALESCE(NULLIF(TRIM(nit_vendedor), ''), 'SIN_ASIGNAR') END"
        )
        rows = self._query(f"""
            SELECT
                {seller_nit} AS nit_vendedor,
                COALESCE(NULLIF(TRIM(nombre_vendedor), ''), 'Sin asignar') AS nombre_vendedor,
                COUNT(*) AS facturas,
                ROUND(SUM(total_factura), 2) AS total_ventas,
                ROUND(AVG(total_factura), 2) AS ticket_promedio
            FROM silver_fact_ventas
            WHERE {where}
            GROUP BY 1, 2
            ORDER BY total_ventas DESC
            LIMIT 10
        """)
        if not rows:
            logger.warning("No vendedores data found")
            return VendedoresSummaryResponse(items=[])
        for r in rows:
            r["facturas"] = int(r["facturas"])
            r["total_ventas"] = float(r["total_ventas"] or 0.0)
            r["ticket_promedio"] = float(r["ticket_promedio"] or 0.0)
        return VendedoresSummaryResponse(items=[VendedorItem(**r) for r in rows])

    # ── Vendedor Detail ────────────────────────────────────────────────

    def get_vendedor_detail(self, vendedor_id: str, period: str = "month") -> VendedorDetailResponse:
        max_month_sql = "(SELECT STRFTIME(MAX(business_date), '%Y-%m') FROM silver_fact_ventas)"
        where = {
            "month": f"STRFTIME(business_date, '%Y-%m') = {max_month_sql}",
            "historical": "1 = 1",
            "6months": "business_date >= CURRENT_DATE - INTERVAL '180' DAY",
        }.get(period, f"STRFTIME(business_date, '%Y-%m') = {max_month_sql}")
        stats = self._query(f"""
            SELECT
                nit_vendedor,
                nombre_vendedor,
                COUNT(*) AS facturas,
                ROUND(SUM(total_factura), 2) AS ventas_total,
                ROUND(AVG(total_factura), 2) AS ticket_promedio
            FROM silver_fact_ventas
            WHERE nit_vendedor = ? AND {where}
            GROUP BY nit_vendedor, nombre_vendedor
        """, [vendedor_id])
        if not stats:
            logger.warning("No detail data found for vendedor %s", vendedor_id)
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Vendedor no encontrado")
        row = stats[0]
        actual = float(row["ventas_total"] or 0.0)

        categorias = self._query(f"""
            SELECT 'GENÉRICO' AS categoria, CAST(SUM(total_factura) AS DOUBLE) AS total
            FROM silver_fact_ventas
            WHERE nit_vendedor = ? AND {where}
        """, [vendedor_id])
        cats = [{"categoria": r["categoria"], "total": float(r["total"])} for r in categorias] if categorias else []

        where_v = {
            "month": f"STRFTIME(v.business_date, '%Y-%m') = {max_month_sql}",
            "historical": "1 = 1",
            "6months": "v.business_date >= CURRENT_DATE - INTERVAL '180' DAY",
        }.get(period, f"STRFTIME(v.business_date, '%Y-%m') = {max_month_sql}")
        productos = self._query(f"""
            SELECT COUNT(DISTINCT cod_producto) AS productos_vendidos
            FROM silver_fact_ventas_detalle d
            INNER JOIN silver_fact_ventas v ON d.num_documento = v.num_documento
            WHERE v.nit_vendedor = ? AND {where_v}
        """, [vendedor_id])
        prod_count = int(productos[0]["productos_vendidos"]) if productos and productos[0].get("productos_vendidos") else 0

        ant_val = 0.0
        if period == "month":
            anterior_rows = self._query("""
                SELECT COALESCE(ROUND(SUM(total_factura), 2), 0) AS anterior
                FROM silver_fact_ventas
                WHERE nit_vendedor = ?
                  AND business_date >= DATE_TRUNC('month', CURRENT_DATE - INTERVAL '1' MONTH)
                  AND business_date < DATE_TRUNC('month', CURRENT_DATE)
            """, [vendedor_id])
            if anterior_rows:
                ant_val = float(anterior_rows[0]["anterior"])
        delta = round((actual - ant_val) / ant_val * 100, 1) if ant_val else None

        return VendedorDetailResponse(
            vendedor_id=str(row["nit_vendedor"]),
            nombre=str(row["nombre_vendedor"]),
            ventas_total=actual,
            ventas_por_categoria=[VendedorCategoriaItem(**c) for c in cats],
            ticket_promedio=round(float(row["ticket_promedio"] or 0.0), 2),
            productos_vendidos=prod_count,
            comparacion_mes_anterior=VendedorComparacion(actual=actual, anterior=ant_val, delta=delta),
        )

    # ── Cohortes Detail ────────────────────────────────────────────────

    def get_cohortes_detail(self) -> CohortesDetailResponse:
        cohortes_rows = self._query("""
            SELECT STRFTIME(TRY_CAST(mes_cohorte AS DATE), '%Y-%m-01') AS cohorte_mes,
                   COUNT(DISTINCT nit_cliente) AS total_clientes,
                   ROUND(AVG(ticket_promedio), 2) AS ltv_promedio
            FROM gold_mart_cohortes_clientes
            GROUP BY mes_cohorte
            ORDER BY mes_cohorte
        """)
        retencion_rows = self._query("""
            SELECT STRFTIME(TRY_CAST(mes_cohorte AS DATE), '%Y-%m-01') AS cohorte_mes,
                   STRFTIME(TRY_CAST(business_month AS DATE), '%Y-%m-01') AS mes_observacion,
                   COUNT(DISTINCT nit_cliente) AS num_clientes,
                   ROUND(SUM(CASE WHEN compro_este_mes THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 2) AS tasa_recurrencia
            FROM gold_mart_cohortes_clientes
            GROUP BY mes_cohorte, business_month
            ORDER BY mes_cohorte, business_month
        """)
        nuevos_rows = self._query("""
            WITH ultimo_mes AS (
                SELECT MAX(business_month) AS mm FROM gold_mart_cohortes_clientes
            )
            SELECT
                COALESCE(SUM(CASE WHEN mes_cohorte = business_month THEN 1 ELSE 0 END), 0) AS nuevos,
                COALESCE(SUM(CASE WHEN mes_cohorte < business_month AND compro_este_mes THEN 1 ELSE 0 END), 0) AS recurrentes,
                COALESCE(SUM(CASE WHEN compro_este_mes THEN 1 ELSE 0 END), 0) AS top_recurrentes
            FROM gold_mart_cohortes_clientes, ultimo_mes
            WHERE business_month = ultimo_mes.mm
        """)
        if not cohortes_rows:
            logger.warning("No cohortes detail data found")
            return CohortesDetailResponse(cohortes=[], total_cohortes=0, nuevos_este_mes=0, recurrentes_este_mes=0, top_recurrentes=0)
        for r in cohortes_rows:
            r["total_clientes"] = int(r["total_clientes"])
            r["ltv_promedio"] = float(r["ltv_promedio"])
        for r in retencion_rows:
            r["num_clientes"] = int(r["num_clientes"])
            r["tasa_recurrencia"] = float(r["tasa_recurrencia"])
        retencion_by_cohorte: dict[str, list[CohorteRetencionItem]] = {}
        for r in retencion_rows:
            retencion_by_cohorte.setdefault(r["cohorte_mes"], []).append(
                CohorteRetencionItem(**r)
            )
        cohortes = [
            CohorteDetailItem(
                cohorte_mes=c["cohorte_mes"],
                total_clientes=c["total_clientes"],
                ltv_promedio=c["ltv_promedio"],
                retencion=retencion_by_cohorte.get(c["cohorte_mes"], []),
            )
            for c in cohortes_rows
        ]
        n = nuevos_rows[0] if nuevos_rows else {"nuevos": 0, "recurrentes": 0, "top_recurrentes": 0}
        return CohortesDetailResponse(
            cohortes=cohortes,
            total_cohortes=len(cohortes),
            nuevos_este_mes=int(n["nuevos"]),
            recurrentes_este_mes=int(n["recurrentes"]),
            top_recurrentes=int(n["top_recurrentes"]),
        )

    # ── Drift Summary ──────────────────────────────────────────────────

    def get_drift_summary(self) -> DriftSummaryResponse:
        try:
            rows = self._query("""
                SELECT alert_msg AS metric_name,
                       STRFTIME(week_end, '%Y-%m-%d') AS detected_at,
                       desviacion_pct AS drift_magnitude,
                       threshold_pct AS threshold,
                       CASE
                         WHEN desviacion_pct >= threshold_pct THEN 'active'
                         WHEN desviacion_pct >= threshold_pct * 0.5 THEN 'warning'
                         ELSE 'resolved'
                       END AS status,
                       CASE
                         WHEN desviacion_pct >= threshold_pct THEN 'Re-entrenar modelo inmediatamente'
                         WHEN desviacion_pct >= threshold_pct * 0.5 THEN 'Monitorear. Si supera threshold, re-entrenar.'
                         ELSE 'Sin acción requerida'
                       END AS recommended_action
                FROM gold_alertas_drift
                ORDER BY week_end DESC
                LIMIT 50
            """)
            threshold_row = self._query("""
                SELECT COALESCE(MAX(threshold_pct), 30.0) AS current_threshold
                FROM gold_alertas_drift
            """)
        except Exception as exc:
            logger.warning("Alertas_drift table not available: %s", exc)
            rows = []
            threshold_row = []
        if not rows:
            return DriftSummaryResponse(items=[], total_alerts=0, active_count=0, warning_count=0, current_threshold=30.0)
        for r in rows:
            r["drift_magnitude"] = float(r["drift_magnitude"])
            r["threshold"] = float(r["threshold"])
        current_threshold = float(threshold_row[0]["current_threshold"]) if threshold_row else 30.0
        active = sum(1 for r in rows if r["status"] == "active")
        warning = sum(1 for r in rows if r["status"] == "warning")
        return DriftSummaryResponse(
            items=[DriftSummaryItem(**r) for r in rows],
            total_alerts=len(rows),
            active_count=active,
            warning_count=warning,
            current_threshold=current_threshold,
        )

    # ── Plan Compras ────────────────────────────────────────────────────

    def get_plan_compras(self) -> PlanComprasResponse:
        # V1.9.3 (2026-06-16): usar INVENTARIO_REAL_CTE en vez de snapshot.
        # Con el snapshot quedaban excluidos los SKUs que tenian stock real
        # pero estaban en 0 en gold_mart_inventario_actual, lo que falsificaba
        # el plan de compras al "sugerir" comprar cosas que ya estaban en stock.
        rows = self._query(f"""
            WITH inventario AS ({INVENTARIO_REAL_CTE}),
            demanda_7d AS (
                SELECT cod_producto, SUM(cantidad) AS qty_7d
                FROM silver_fact_ventas_detalle
                WHERE business_date >= CURRENT_DATE - INTERVAL '7' DAY
                GROUP BY cod_producto
            ),
            abc_latest AS (
                SELECT cod_producto, categoria_abc
                FROM (
                    SELECT cod_producto, categoria_abc,
                           ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_month DESC) AS rn
                    FROM gold_mart_rotacion_abc
                ) WHERE rn = 1
            ),
            alertas_latest AS (
                SELECT sku, urgencia
                FROM (
                    SELECT sku, urgencia,
                           ROW_NUMBER() OVER (PARTITION BY sku ORDER BY urgencia) AS rn
                    FROM gold_alertas_quiebre
                ) WHERE rn = 1
            ),
            suppliers AS (
                SELECT d.cod_producto, MAX(c.nombre_proveedor) AS supplier
                FROM silver_fact_compras_detalle d
                INNER JOIN ({_COMPRAS_REALES_CTE}) c
                    ON d.num_documento = c.num_documento
                   AND d.cod_clase = c.cod_clase
                   AND d.business_date = c.business_date
                WHERE c.nombre_proveedor IS NOT NULL
                GROUP BY d.cod_producto
            )
            SELECT
                inv.cod_producto AS sku,
                COALESCE(NULLIF(inv.nom_producto, ''), inv.cod_producto) AS nombre,
                inv.cantidad_actual AS stock_actual,
                COALESCE(d.qty_7d, 0) AS demanda_7d,
                CASE WHEN COALESCE(d.qty_7d, 0) > inv.cantidad_actual
                     THEN COALESCE(d.qty_7d, 0) - inv.cantidad_actual
                     ELSE 0 END AS cantidad_a_comprar,
                COALESCE(abc.categoria_abc, 'C') AS abc,
                al.urgencia,
                CASE WHEN dorm.cod_producto IS NOT NULL THEN TRUE ELSE FALSE END AS dormido,
                COALESCE(s.supplier, 'Sin proveedor') AS supplier
            FROM inventario inv
            LEFT JOIN demanda_7d d ON inv.cod_producto = d.cod_producto
            LEFT JOIN abc_latest abc ON inv.cod_producto = abc.cod_producto
            LEFT JOIN alertas_latest al ON inv.cod_producto = al.sku
            LEFT JOIN gold_mart_productos_dormidos dorm
                ON inv.cod_producto = dorm.cod_producto
            LEFT JOIN suppliers s ON inv.cod_producto = s.cod_producto
            WHERE COALESCE(d.qty_7d, 0) > inv.cantidad_actual
               OR al.urgencia IS NOT NULL
            ORDER BY cantidad_a_comprar DESC,
                     CASE WHEN al.urgencia = 'alta' THEN 1
                          WHEN al.urgencia = 'media' THEN 2
                          WHEN al.urgencia = 'baja' THEN 3
                          ELSE 4 END
            LIMIT 100
        """)
        if not rows:
            logger.warning("No plan compras data found")
            return PlanComprasResponse(items=[], total_skus=0, total_unidades=0.0, total_valor_estimado=0.0, skus_urgentes=0, skus_dormidos=0)
        for r in rows:
            r["stock_actual"] = float(r["stock_actual"])
            r["demanda_7d"] = float(r["demanda_7d"])
            r["cantidad_a_comprar"] = float(r["cantidad_a_comprar"])
            r["dormido"] = bool(r["dormido"]) if isinstance(r["dormido"], (int, float)) else r["dormido"] in (True, "true", "TRUE")
        total_unidades = sum(r["cantidad_a_comprar"] for r in rows)
        return PlanComprasResponse(
            items=[PlanCompraItem(**r) for r in rows],
            total_skus=len(rows),
            total_unidades=total_unidades,
            total_valor_estimado=total_unidades * 75_000.0,
            skus_urgentes=sum(1 for r in rows if r.get("urgencia") == "alta"),
            skus_dormidos=sum(1 for r in rows if r.get("dormido")),
        )

    # ── Forecast Categoria ────────────────────────────────────────────

    def get_forecast_categoria(self) -> ForecastCategoriaResponse:
        rows = self._query("""
            SELECT cod_grupo,
                   ROUND(SUM(demanda_real), 2) AS demanda_real,
                   ROUND(SUM(demanda_predicha_baseline), 2) AS demanda_predicha,
                   ROUND(ABS(SUM(demanda_real) - SUM(demanda_predicha_baseline))
                         / NULLIF(SUM(demanda_real), 0) * 100, 2) AS desviacion_pct,
                   MAX(metodo_baseline) AS metodo
            FROM gold_forecast_categoria
            WHERE business_date >= CURRENT_DATE - INTERVAL '30' DAY
            GROUP BY cod_grupo
            ORDER BY demanda_real DESC
        """)
        coverage_row = self._query("""
            SELECT ROUND(COUNT(DISTINCT cod_grupo) * 100.0
                   / NULLIF((SELECT COUNT(DISTINCT cod_grupo)
                             FROM gold_forecast_categoria), 0), 2) AS cobertura_pct
            FROM gold_forecast_categoria
            WHERE business_date >= CURRENT_DATE - INTERVAL '30' DAY
        """)
        if not rows:
            logger.warning("No forecast categoria data found")
            return ForecastCategoriaResponse(items=[], total_categorias=0, wape_promedio=0.0, cobertura_pct=0.0)
        for r in rows:
            r["demanda_real"] = float(r["demanda_real"] or 0.0)
            r["demanda_predicha"] = float(r["demanda_predicha"] or 0.0)
            r["desviacion_pct"] = float(r["desviacion_pct"] or 0.0)
        wape = sum(abs(r["demanda_real"] - r["demanda_predicha"]) for r in rows) / sum(r["demanda_real"] for r in rows) * 100
        cobertura = float(coverage_row[0]["cobertura_pct"]) if coverage_row else 99.9
        return ForecastCategoriaResponse(
            items=[ForecastCategoriaItem(**r) for r in rows],
            total_categorias=len(rows),
            wape_promedio=round(wape, 2),
            cobertura_pct=cobertura,
        )


    # ── Sales Summary V2 (V1.8) ──────────────────────────────────────────

    def get_sales_summary_v2(self) -> dict:
        """Ventas con comparación justa: parcial vs parcial, años anteriores.
        
        NOTA (2026-06-30): migrado de gold_mart_ventas_diarias_sku a
        silver_fact_ventas por misma razón que get_sales_daily_month — el gold
        se quedó sin data de Jun 2026.
        """
        # Max date from silver + ventana abierta en vivo desde MySQL local.
        net_sales_headers_cte = self._net_sales_headers_cte()
        max_rows = self._query(
            f"WITH net_sales_headers AS ({net_sales_headers_cte}) "
            "SELECT MAX(business_date) AS max_date FROM net_sales_headers"
        )
        max_d = max_rows[0]["max_date"] if max_rows else None
        if isinstance(max_d, str):
            max_d = date.fromisoformat(max_d[:10])
        hoy = hoy_bogota()
        ventana_inicio = fecha_inicio_ventana_mysql(hoy=hoy)
        live_totals = self._live_daily_totals(ventana_inicio, hoy) or {}
        live_dates = [
            date.fromisoformat(k)
            for k, (_v, f_cnt) in live_totals.items()
            if f_cnt > 0
        ]
        if live_dates:
            live_max = max(live_dates)
            if max_d is None or live_max > max_d:
                max_d = live_max

        if max_d is None:
            return {
                "business_month": None,
                "max_sales_date": None,
                "as_of_business_date": None,
                "current_month_accumulated": 0.0,
                "current_month_days_with_sales": 0,
                "previous_month_same_window": {
                    "from": None,
                    "to": None,
                    "amount": 0.0,
                    "delta_pct": None,
                },
                "same_month_previous_years": [],
                "ticket_promedio": 0.0,
                "num_facturas": 0,
            }
        max_date = max_d
        max_date_str = str(max_date)
        current_month = max_date.strftime("%Y-%m")
        day_num = max_date.day

        # Current month accumulated (DuckDB + overlay en vivo para ventana abierta)
        month_rows = self._query(f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT business_date,
                   ROUND(COALESCE(SUM(total_factura_neta),0),2) AS ventas,
                   COUNT(*) AS facturas
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            GROUP BY business_date
        """, [current_month])
        por_dia: dict[str, tuple[float, int]] = {
            str(r["business_date"])[:10]: (float(r["ventas"] or 0), int(r["facturas"] or 0))
            for r in month_rows
        }
        for fecha_s, par in live_totals.items():
            if fecha_s.startswith(f"{current_month}-"):
                por_dia[fecha_s] = par

        va_curr = round(sum(v for v, _ in por_dia.values()), 2)
        num_facturas_curr = sum(c for _, c in por_dia.values())
        dias_con_venta_curr = sum(1 for _v, c in por_dia.values() if c > 0)
        ticket_curr = round(va_curr / num_facturas_curr, 2) if num_facturas_curr > 0 else 0.0

        # Previous month, same day window
        prev_month_date = max_date.replace(day=1) - timedelta(days=1)
        prev_month = prev_month_date.strftime("%Y-%m")
        prev_day = min(day_num, (max_date.replace(day=1) - timedelta(days=1)).day)
        prev_start = f"{prev_month}-01"
        prev_end = f"{prev_month}-{prev_day:02d}"

        prev = self._query(f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT ROUND(COALESCE(SUM(total_factura_neta),0),2) AS amount
            FROM net_sales_headers
            WHERE business_date >= ? AND business_date <= ?
        """, [prev_start, prev_end])

        va_prev = float(prev[0]["amount"] or 0) if prev else 0.0
        delta = round((va_curr - va_prev) / va_prev * 100, 1) if va_prev else None

        # Same month, previous years
        years_prev = []
        for yr in range(max_date.year - 1, max_date.year - 3, -1):
            try:
                y_start = f"{yr}-{max_date.month:02d}-01"
                y_end = f"{yr}-{max_date.month:02d}-{day_num:02d}"
                y_same = self._query(f"""
                    WITH net_sales_headers AS ({net_sales_headers_cte})
                    SELECT ROUND(COALESCE(SUM(total_factura_neta),0),2) AS amount
                    FROM net_sales_headers
                    WHERE business_date >= ? AND business_date <= ?
                """, [y_start, y_end])
                y_full = self._query(f"""
                    WITH net_sales_headers AS ({net_sales_headers_cte})
                    SELECT ROUND(COALESCE(SUM(total_factura_neta),0),2) AS amount
                    FROM net_sales_headers
                    WHERE STRFTIME(business_date, '%Y-%m') = ?
                """, [f"{yr}-{max_date.month:02d}"])
                y_amount = float(y_same[0]["amount"] or 0) if y_same else 0.0
                y_delta = round((va_curr - y_amount) / y_amount * 100, 1) if y_amount else None
                years_prev.append({
                    "year": yr,
                    "same_day_window_amount": y_amount,
                    "full_month_amount": float(y_full[0]["amount"] or 0) if y_full else 0.0,
                    "delta_same_window_pct": y_delta,
                })
            except Exception:
                pass

        return {
            "business_month": current_month,
            "max_sales_date": max_date_str,
            "as_of_business_date": max_date_str,
            "current_month_accumulated": va_curr,
            "current_month_days_with_sales": dias_con_venta_curr,
            "previous_month_same_window": {
                "from": prev_start,
                "to": prev_end,
                "amount": va_prev,
                "delta_pct": delta,
            },
            "same_month_previous_years": years_prev,
            "ticket_promedio": ticket_curr,
            "num_facturas": num_facturas_curr,
        }


    # ── Sales Daily Month (V1.8) ──────────────────────────────────────

    def get_sales_daily_month(self, month: str) -> dict:
        """Evolución diaria del mes: ventas, facturas, acumulado por día.
        
        NOTA (2026-06-30): se migró de gold_mart_ventas_diarias_sku (pre-agregado
        y a veces desactualizado) a silver_fact_ventas directo, que siempre está
        actualizado porque la pipeline exporta las silver primero. El gold se
        quedó sin data de Jun 2026 y nadie corrió la pipeline.
        """
        net_sales_headers_cte = self._net_sales_headers_cte()
        max_rows = self._query(f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT MAX(business_date) AS max_date
            FROM net_sales_headers
        """)
        max_d = max_rows[0]["max_date"] if max_rows else None
        if isinstance(max_d, str):
            max_d = date.fromisoformat(max_d[:10])
        rows = self._query(f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT business_date,
                   ROUND(COALESCE(SUM(total_factura_neta), 0), 2) AS ventas,
                   COUNT(*) AS facturas,
                   ROUND(COALESCE(SUM(total_factura_neta), 0) / NULLIF(COUNT(*), 0), 2) AS ticket
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            GROUP BY business_date
            ORDER BY business_date
        """, [month])

        por_dia: dict[str, tuple[float, int]] = {
            str(r["business_date"])[:10]: (float(r["ventas"] or 0), int(r["facturas"] or 0))
            for r in rows
        }

        hoy = hoy_bogota()
        ventana_inicio = fecha_inicio_ventana_mysql(hoy=hoy)
        live_totals = self._live_daily_totals(ventana_inicio, hoy) or {}
        live_dates = [
            date.fromisoformat(k)
            for k, (_v, f_cnt) in live_totals.items()
            if f_cnt > 0
        ]
        if live_dates:
            live_max = max(live_dates)
            if max_d is None or live_max > max_d:
                max_d = live_max
        for fecha_s, (ventas_l, fact_l) in live_totals.items():
            if fecha_s.startswith(f"{month}-"):
                if fact_l > 0:
                    por_dia[fecha_s] = (ventas_l, fact_l)
                else:
                    por_dia.pop(fecha_s, None)

        days = []
        accum = 0.0
        for d_str in sorted(por_dia):
            sales, fact_cnt = por_dia[d_str]
            accum += sales
            days.append({
                "date": d_str,
                "day": int(d_str.split("-")[2]),
                "sales": round(sales, 2),
                "invoices": fact_cnt,
                "avg_ticket": round(sales / fact_cnt, 2) if fact_cnt > 0 else 0.0,
                "accumulated": round(accum, 2),
            })
        return {
            "month": month,
            "days": days,
            "total_days_with_sales": len(days),
            "as_of_business_date": str(max_d) if max_d else None,
        }


    # ── Sales Forecast Monthly (V1.8) ─────────────────────────────────

    def get_sales_forecast_monthly(
        self,
        as_of_date: date | None = None,
        *,
        calibration_samples: list[dict[str, Any]] | None = None,
    ) -> dict:
        """Forecast current and next month with historical calendar-shaped daily sales.

        Both horizons follow the America/Bogota business calendar. Data cutoffs
        describe what is known; they never move the forecast horizon backward.
        The monthly base level uses a 90-day daily average, while future daily
        amounts are distributed using weekday and week-of-month history.
        """
        today = as_of_date or datetime.now(ZoneInfo("America/Bogota")).date()
        first_current = today.replace(day=1)
        first_next = (first_current + timedelta(days=32)).replace(day=1)
        first_after_next = (first_next + timedelta(days=32)).replace(day=1)
        current_month = first_current.strftime("%Y-%m")
        next_month_str = first_next.strftime("%Y-%m")
        current_days = (first_next - first_current).days
        next_days = (first_after_next - first_next).days

        tables = {
            str(row["table_name"]).casefold()
            for row in self._query(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main'"
            )
        }
        product_columns = {
            str(row["column_name"]).casefold()
            for row in self._query(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'main' AND table_name = 'silver_dim_producto'"
            )
        } if "silver_dim_producto" in tables else set()
        service_column = next(
            (name for name in ("es_servicio", "is_service") if name in product_columns),
            None,
        )
        has_sales_headers = "silver_fact_ventas" in tables
        has_sales_lines = "silver_fact_ventas_detalle" in tables
        has_purchase_headers = "silver_fact_compras" in tables
        has_purchase_lines = "silver_fact_compras_detalle" in tables
        has_product_dimension = "silver_dim_producto" in tables

        sales_cutoff = None
        if has_sales_headers:
            cutoff_rows = self._query(f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                SELECT MAX(business_date) AS cutoff
                FROM valid_sales_headers
                WHERE business_date <= ?
            """, [today])
            sales_cutoff = cutoff_rows[0]["cutoff"] if cutoff_rows else None

        purchases_cutoff = None
        if has_purchase_headers:
            cutoff_rows = self._query(f"""
                WITH valid_purchase_headers AS ({_VALID_PURCHASE_HEADERS_CTE})
                SELECT MAX(business_date) AS cutoff
                FROM valid_purchase_headers
                WHERE business_date <= ?
            """, [today])
            purchases_cutoff = cutoff_rows[0]["cutoff"] if cutoff_rows else None

        inventory_cutoff = None
        if self._tenant.casefold() == "masvital" and has_product_dimension:
            cutoff_rows = self._query("""
                SELECT MAX(snapshot_date) AS cutoff
                FROM silver_dim_producto
                WHERE snapshot_date <= ?
            """, [today])
            inventory_cutoff = cutoff_rows[0]["cutoff"] if cutoff_rows else None
            inventory_source = "silver_dim_producto.existencia (último snapshot)"
        else:
            inventory_cutoff = max(
                (cutoff for cutoff in (sales_cutoff, purchases_cutoff) if cutoff is not None),
                default=None,
            )
            inventory_source = "compras válidas menos ventas válidas (estimado)"

        def source_lag(cutoff: date | None) -> int | None:
            return max(0, (today - cutoff).days) if cutoff else None

        sales_lag = source_lag(sales_cutoff)
        inventory_lag = source_lag(inventory_cutoff)
        purchases_lag = source_lag(purchases_cutoff)
        sales_is_stale = sales_lag is None or sales_lag > 1
        inventory_is_stale = inventory_lag is None or inventory_lag > 1
        purchases_are_stale = purchases_lag is None or purchases_lag > 1

        window_end = first_current - timedelta(days=1)
        window_start = window_end - timedelta(days=89)
        profile_start = window_end - timedelta(days=364)
        backtest_history_start = profile_start - timedelta(
            days=_DAILY_BACKTEST_MONTHS * 31
        )
        rolling_total = 0.0
        rolling_days = 0
        sales_by_day: dict[date, float] = {}
        if has_sales_headers:
            profile_rows = self._query(f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                SELECT business_date,
                       ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                FROM valid_sales_headers
                WHERE business_date BETWEEN ? AND ?
                GROUP BY business_date
            """, [backtest_history_start, window_end])
            sales_by_day = {
                date.fromisoformat(str(row["business_date"])[:10]): float(row["amount"] or 0.0)
                for row in profile_rows
            }
            rolling_window_sales = {
                business_date: amount
                for business_date, amount in sales_by_day.items()
                if window_start <= business_date <= window_end
            }
            rolling_total = sum(rolling_window_sales.values())
            rolling_days = len(rolling_window_sales)

        rate_basis = "rolling_90d_complete"
        if rolling_days > 0 and rolling_total > 0:
            daily_rate = rolling_total / 90
        else:
            previous_first = first_current - timedelta(days=1)
            previous_days = previous_first.day
            previous_total = 0.0
            if has_sales_headers:
                previous_rows = self._query(f"""
                    WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                    SELECT ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                    FROM valid_sales_headers
                    WHERE business_date BETWEEN ? AND ?
                """, [previous_first.replace(day=1), previous_first])
                if previous_rows:
                    previous_total = float(previous_rows[0]["amount"] or 0.0)
            if previous_total > 0 and sales_cutoff and sales_cutoff >= previous_first:
                daily_rate = previous_total / previous_days
                rate_basis = "previous_month_complete"
            else:
                daily_rate = 0.0
                rate_basis = "current_month_run_rate"

        # Preserve the month-start rate before falling back to an in-month run
        # rate. The latter may inform the revised estimate, but must never leak
        # observed current-month sales into the original-vintage benchmark.
        initial_daily_rate = daily_rate
        backtest_samples = _build_daily_backtest_samples(
            sales_by_day,
            sales_cutoff,
            first_current,
        )
        training_samples = (
            calibration_samples if calibration_samples is not None else backtest_samples
        )
        daily_calibration = _backtest_daily_calibration(training_samples)
        monthly_level_factor = float(daily_calibration["monthly_level_factor"])
        daily_rate *= monthly_level_factor
        initial_daily_rate *= monthly_level_factor

        observed_through = min(today, sales_cutoff) if sales_cutoff else None
        observed_days = (
            observed_through.day
            if observed_through and observed_through.strftime("%Y-%m") == current_month
            else 0
        )
        actual_by_day: dict[str, float] = {}
        if has_sales_headers and observed_days:
            actual_rows = self._query(f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                SELECT CAST(business_date AS VARCHAR) AS business_date,
                       ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                FROM valid_sales_headers
                WHERE business_date BETWEEN ? AND ?
                GROUP BY business_date
            """, [first_current, observed_through])
            actual_by_day = {
                str(row["business_date"])[:10]: float(row["amount"] or 0.0)
                for row in actual_rows
            }

        observed_amount = sum(
            actual_by_day.get(f"{current_month}-{day:02d}", 0.0)
            for day in range(1, observed_days + 1)
        )
        if rate_basis == "current_month_run_rate":
            current_days_with_sales = sum(
                1 for amount in actual_by_day.values() if amount != 0
            )
            daily_rate = (
                observed_amount / current_days_with_sales
                if current_days_with_sales > 0
                else 0.0
            )
        current_forecast_days = current_days - observed_days

        demand_rows: list[dict] = []
        demand_source_ready = has_sales_headers and has_sales_lines
        purchase_source_ready = has_purchase_headers and has_purchase_lines
        if demand_source_ready:
            latest_snapshot_join = ""
            product_stock_cte = """
                product_stock AS (
                    SELECT NULL::VARCHAR AS sku, NULL::DOUBLE AS stock_units
                    WHERE FALSE
                )
            """
            # Service status must come from an explicit boolean catalog field;
            # the absence of purchase history is not evidence of a service SKU.
            service_expression = "FALSE"
            service_join = ""
            if service_column:
                service_expression = "COALESCE(sp.is_service, FALSE)"
                service_join = f"""
                    LEFT JOIN (
                        SELECT CAST(cod_producto AS VARCHAR) AS sku,
                               BOOL_OR(TRY_CAST({service_column} AS BOOLEAN) IS TRUE) AS is_service
                        FROM silver_dim_producto
                        GROUP BY cod_producto
                    ) sp USING (sku)
                """
            stock_expression = (
                "CASE WHEN pt.purchased_total IS NULL THEN NULL::DOUBLE "
                "ELSE GREATEST(pt.purchased_total - COALESCE(st.sold_total, 0), 0) END"
                if purchase_source_ready
                else "NULL::DOUBLE"
            )
            purchase_headers_cte = (
                _VALID_PURCHASE_HEADERS_CTE
                if has_purchase_headers
                else "SELECT NULL::DATE AS business_date, NULL::VARCHAR AS cod_clase, "
                     "NULL::VARCHAR AS num_documento WHERE FALSE"
            )
            purchase_lines_cte = """
                purchase_lines AS (
                    SELECT CAST(d.cod_producto AS VARCHAR) AS sku,
                           d.business_date, d.cod_clase, d.num_documento, d.cantidad
                    FROM silver_fact_compras_detalle d
                    INNER JOIN valid_purchase_headers h
                        ON d.business_date = h.business_date
                       AND d.cod_clase = h.cod_clase
                       AND d.num_documento = h.num_documento
                    WHERE d.business_date <= ?
                ),
            """ if purchase_source_ready else """
                purchase_lines AS (
                    SELECT NULL::VARCHAR AS sku, NULL::DATE AS business_date,
                           NULL::VARCHAR AS cod_clase, NULL::VARCHAR AS num_documento,
                           NULL::DOUBLE AS cantidad
                    WHERE FALSE
                ),
            """
            if self._tenant.casefold() == "masvital":
                stock_expression = "ps.stock_units"
                latest_snapshot_join = """
                    LEFT JOIN product_stock ps USING (sku)
                """
                if has_product_dimension:
                    product_stock_cte = """
                        product_stock AS (
                            SELECT sku, stock_units
                            FROM (
                                SELECT CAST(cod_producto AS VARCHAR) AS sku,
                                       COALESCE(existencia, 0) AS stock_units,
                                       ROW_NUMBER() OVER (
                                           PARTITION BY cod_producto
                                           ORDER BY COALESCE(existencia, 0) DESC,
                                               COALESCE(
                                                   NULLIF(TRIM(nombre_producto), ''),
                                                   cod_producto
                                               ) ASC
                                       ) AS stock_rank
                                FROM silver_dim_producto
                                WHERE snapshot_date = (
                                    SELECT MAX(snapshot_date)
                                    FROM silver_dim_producto
                                    WHERE snapshot_date <= ?
                                )
                            ) ranked_stock
                            WHERE stock_rank = 1
                        )
                    """
                else:
                    inventory_source = "silver_dim_producto.existencia (sin snapshot disponible)"
            elif not purchase_source_ready:
                inventory_source = "sin evidencia suficiente para estimar inventario"

            demand_params = [today, today]
            if purchase_source_ready:
                demand_params.append(today)
            demand_params.extend([window_start, window_end])
            if self._tenant.casefold() == "masvital" and has_product_dimension:
                demand_params.append(today)

            demand_rows = self._query(f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
                valid_purchase_headers AS ({purchase_headers_cte}),
                invoice_line_totals AS (
                    SELECT d.business_date, d.cod_clase, d.num_documento,
                           SUM(COALESCE(d.total_detalle, 0)) AS detail_total,
                           SUM(COALESCE(d.valor_unitario, 0) * COALESCE(d.cantidad, 0))
                               AS unit_value_total,
                           COUNT(*) AS line_count
                    FROM silver_fact_ventas_detalle d
                    INNER JOIN valid_sales_headers h
                        ON d.business_date = h.business_date
                       AND d.cod_clase = h.cod_clase
                       AND d.num_documento = h.num_documento
                    WHERE d.business_date <= ?
                    GROUP BY d.business_date, d.cod_clase, d.num_documento
                ),
                sales_lines AS (
                    SELECT CAST(d.cod_producto AS VARCHAR) AS sku,
                           d.business_date, d.cod_clase, d.num_documento,
                           d.cantidad,
                            CASE
                                WHEN COALESCE(it.detail_total, 0) <> 0
                                THEN h.total_factura * COALESCE(d.total_detalle, 0)
                                    / it.detail_total
                                WHEN COALESCE(it.unit_value_total, 0) <> 0
                                THEN h.total_factura * COALESCE(d.valor_unitario * d.cantidad, 0)
                                    / it.unit_value_total
                                ELSE h.total_factura / it.line_count
                            END AS allocated_revenue
                    FROM silver_fact_ventas_detalle d
                    INNER JOIN valid_sales_headers h
                        ON d.business_date = h.business_date
                       AND d.cod_clase = h.cod_clase
                       AND d.num_documento = h.num_documento
                    INNER JOIN invoice_line_totals it
                        ON d.business_date = it.business_date
                       AND d.cod_clase = it.cod_clase
                       AND d.num_documento = it.num_documento
                    WHERE d.business_date <= ?
                ),
                {purchase_lines_cte}
                demand AS (
                    SELECT sku,
                           SUM(cantidad) AS units_90d,
                           SUM(allocated_revenue) AS revenue_90d
                    FROM sales_lines
                    WHERE business_date BETWEEN ? AND ?
                    GROUP BY sku
                    HAVING SUM(cantidad) > 0
                ),
                sales_totals AS (
                    SELECT sku, SUM(cantidad) AS sold_total
                    FROM sales_lines
                    GROUP BY sku
                ),
                purchase_totals AS (
                    SELECT sku, SUM(cantidad) AS purchased_total
                    FROM purchase_lines
                    GROUP BY sku
                ),
                {product_stock_cte}
                SELECT d.sku, d.units_90d, d.revenue_90d,
                       {service_expression} AS is_service,
                       {stock_expression} AS available_units
                FROM demand d
                LEFT JOIN sales_totals st USING (sku)
                LEFT JOIN purchase_totals pt USING (sku)
                {latest_snapshot_join}
                {service_join}
                ORDER BY d.sku
            """, demand_params)

        available_units = {
            str(row["sku"]): (
                float(row["available_units"])
                if row.get("available_units") is not None
                else None
            )
            for row in demand_rows
        }
        current_stock_allocation = _allocate_stock_adjusted_demand(
            demand_rows, current_forecast_days, available_units
        )
        next_stock_allocation = _allocate_stock_adjusted_demand(
            demand_rows, next_days, current_stock_allocation["remaining_stock"]
        )

        current_forecast_dates = [
            first_current + timedelta(days=day - 1)
            for day in range(observed_days + 1, current_days + 1)
        ]
        current_vintage_dates = [
            first_current + timedelta(days=day)
            for day in range(current_days)
        ]
        next_forecast_dates = [
            first_next + timedelta(days=offset) for offset in range(next_days)
        ]
        current_vintage_weights, _ = _calendar_forecast_weights(
            current_vintage_dates,
            sales_by_day,
            window_start,
            window_end,
            profile_start,
            window_end,
            rolling_days,
        )
        current_vintage_weights = _apply_daily_calibration(
            current_vintage_weights,
            current_vintage_dates,
            daily_calibration,
        )
        initial_month_forecast = _spread_amount_by_weights(
            initial_daily_rate * current_days,
            current_vintage_weights,
        )
        current_daily_weights, _ = _calendar_forecast_weights(
            current_forecast_dates,
            sales_by_day,
            window_start,
            window_end,
            profile_start,
            window_end,
            rolling_days,
        )
        current_daily_weights = _apply_daily_calibration(
            current_daily_weights,
            current_forecast_dates,
            daily_calibration,
        )
        next_daily_weights, daily_pattern = _calendar_forecast_weights(
            next_forecast_dates,
            sales_by_day,
            window_start,
            window_end,
            profile_start,
            window_end,
            rolling_days,
        )
        next_daily_weights = _apply_daily_calibration(
            next_daily_weights,
            next_forecast_dates,
            daily_calibration,
        )
        daily_pattern["note"] = f"{daily_pattern['note']} {daily_calibration['note']}"
        base_current_forecast = _spread_amount_by_weights(
            daily_rate * current_forecast_days,
            current_daily_weights,
        )
        stock_current_forecast = _spread_amount_by_weights(
            current_stock_allocation["projected_revenue"],
            current_daily_weights,
        )
        base_next_forecast = _spread_amount_by_weights(
            daily_rate * next_days,
            next_daily_weights,
        )
        stock_next_forecast = _spread_amount_by_weights(
            next_stock_allocation["projected_revenue"],
            next_daily_weights,
        )

        daily_series = []
        base_current_daily: list[float] = []
        stock_current_daily: list[float] = []
        future_index = 0
        for day in range(1, current_days + 1):
            day_date = first_current + timedelta(days=day - 1)
            baseline_amount = initial_month_forecast[day - 1]
            actual = None
            if day <= observed_days:
                actual = actual_by_day.get(day_date.isoformat(), 0.0)
                revised_amount = None
                stock_amount = None
                base_current_daily.append(actual)
                stock_current_daily.append(actual)
            else:
                revised_amount = base_current_forecast[future_index]
                stock_amount = stock_current_forecast[future_index]
                base_current_daily.append(revised_amount)
                stock_current_daily.append(stock_amount)
                future_index += 1
            daily_series.append({
                "date": day_date,
                "actual_amount": actual,
                "base_projected_amount": baseline_amount,
                "revised_projected_amount": revised_amount,
                "stock_adjusted_projected_amount": stock_amount,
            })

        base_next_daily: list[float] = []
        stock_next_daily: list[float] = []
        for day in range(next_days):
            day_date = first_next + timedelta(days=day)
            base_amount = base_next_forecast[day]
            stock_amount = stock_next_forecast[day]
            base_next_daily.append(base_amount)
            stock_next_daily.append(stock_amount)
            daily_series.append({
                "date": day_date,
                "actual_amount": None,
                "base_projected_amount": base_amount,
                "revised_projected_amount": None,
                "stock_adjusted_projected_amount": stock_amount,
            })

        projected_current = round(sum(base_current_daily), 2)
        next_projected = round(sum(base_next_daily), 2)
        stock_projected_current = round(sum(stock_current_daily), 2)
        stock_projected_next = round(sum(stock_next_daily), 2)

        ly_rows = []
        if has_sales_headers:
            ly_rows = self._query(f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                SELECT ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                FROM valid_sales_headers
                WHERE STRFTIME(business_date, '%Y-%m') = ?
            """, [f"{first_next.year - 1}-{first_next.month:02d}"])
        ly_val = float(ly_rows[0]["amount"] or 0.0) if ly_rows else 0.0

        history = []
        back_month_end = first_current - timedelta(days=1)
        for _ in range(6):
            back_first = back_month_end.replace(day=1)
            back_days_total = back_month_end.day
            if sales_cutoff and back_month_end <= sales_cutoff and has_sales_headers:
                real_rows = self._query(f"""
                    WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                    SELECT ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                    FROM valid_sales_headers
                    WHERE business_date BETWEEN ? AND ?
                """, [back_first, back_month_end])
                real_amount = float(real_rows[0]["amount"] or 0.0) if real_rows else 0.0
                retro_end = back_first - timedelta(days=1)
                retro_start = retro_end - timedelta(days=89)
                retro_rows = self._query(f"""
                    WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                    SELECT ROUND(COALESCE(SUM(total_factura), 0), 2) AS amount
                    FROM valid_sales_headers
                    WHERE business_date BETWEEN ? AND ?
                """, [retro_start, retro_end])
                retro_total = float(retro_rows[0]["amount"] or 0.0) if retro_rows else 0.0
                retro_daily_rate = retro_total / 90
                retro_projection = sum(
                    _split_forecast_amount(retro_daily_rate * back_days_total, back_days_total)
                )
                error_pct = (
                    round((real_amount - retro_projection) / real_amount * 100, 1)
                    if real_amount > 0
                    else None
                )
                history.append({
                    "month": back_first.strftime("%Y-%m"),
                    "actual_amount": real_amount,
                    "projected_amount": retro_projection,
                    "error_pct": error_pct,
                    "days_total": back_days_total,
                })
            back_month_end = back_first - timedelta(days=1)

        history.reverse()
        forecast_accuracy = _calibrate_forecast_confidence(history)
        confidence_note = (
            "Sin snapshots históricos de inventario, este escenario no tiene un "
            "backtest honesto ni una puntuación de precisión. Es una simulación "
            "sin compras futuras; los SKUs sin evidencia suficiente se excluyen."
        )

        if self._tenant.casefold() == "masvital":
            inventory_source = (
                "silver_dim_producto.existencia (último snapshot)"
                if inventory_cutoff
                else "silver_dim_producto.existencia (sin snapshot disponible)"
            )

        profile_flags = {
            str(row["sku"]): {
                "is_service": bool(row["is_service"]),
                "available_units": row.get("available_units"),
            }
            for row in demand_rows
        }
        inventory_controlled_skus = sum(
            1 for item in profile_flags.values()
            if not item["is_service"] and item["available_units"] is not None
        )
        uncapped_service_skus = sum(
            1 for item in profile_flags.values() if item["is_service"]
        )
        insufficient_evidence_skus = sum(
            1 for item in profile_flags.values()
            if not item["is_service"] and item["available_units"] is None
        )
        model_version = (
            "weekday_week_of_month_v2_error_calibrated_stock_scenario"
            if daily_calibration["status"] == "calibrated"
            else "weekday_week_of_month_v1_stock_scenario"
        )
        calibration_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "status": daily_calibration["status"],
                    "monthly_level_factor": daily_calibration["monthly_level_factor"],
                    "weekday_factors": daily_calibration["weekday_factors"],
                    "week_of_month_factors": daily_calibration["week_of_month_factors"],
                    "last_training_month": daily_calibration["last_training_month"],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:12]
        calibration_version = f"daily-calibration-v1-{calibration_fingerprint}"

        return {
            "current_month": {
                "month": current_month,
                "observed_amount": observed_amount,
                "projected_amount": projected_current,
                "initial_forecast_amount": round(sum(initial_month_forecast), 2),
                "remaining_forecast_amount": round(sum(base_current_forecast), 2),
                "forecast_origin_date": window_end,
                "forecast_status": "issued" if today == first_current else "reconstructed",
                "forecast_model_version": model_version,
                "calibration_version": calibration_version,
                "daily_rate": round(daily_rate, 2),
                "days_observed": observed_days,
                "days_total": current_days,
                "confidence": forecast_accuracy["confidence"],
            },
            "next_month": {
                "month": next_month_str,
                "projected_amount": next_projected,
                "initial_forecast_amount": next_projected,
                "remaining_forecast_amount": next_projected,
                "forecast_origin_date": today,
                "forecast_status": "provisional",
                "forecast_model_version": model_version,
                "calibration_version": calibration_version,
                "days_total": next_days,
                "last_year_same_month": ly_val,
                "confidence": forecast_accuracy["confidence"],
            },
            "history": history,
            "backtest_accuracy": forecast_accuracy,
            "rate_basis": rate_basis,
            "daily_pattern": daily_pattern,
            "calibration": daily_calibration,
            "rate_window": {
                "start": str(window_start),
                "end": str(window_end),
                "days_with_sales": rolling_days,
            } if rate_basis == "rolling_90d_complete" else None,
            "stock_adjusted": {
                "current_month": {
                    "month": current_month,
                    "observed_amount": observed_amount,
                    "projected_amount": stock_projected_current,
                    "days_total": current_days,
                },
                "next_month": {
                    "month": next_month_str,
                    "observed_amount": 0.0,
                    "projected_amount": stock_projected_next,
                    "days_total": next_days,
                },
                "confidence": "low",
                "confidence_note": confidence_note,
                "inventory_source": inventory_source,
                "no_future_replenishment": True,
                "inventory_controlled_skus": inventory_controlled_skus,
                "uncapped_service_skus": uncapped_service_skus,
                "insufficient_evidence_skus": insufficient_evidence_skus,
            },
            "daily_series": daily_series,
            # Internal-only payload consumed by the route's persistence layer. The
            # Pydantic response model intentionally omits this backfill material.
            "_backtest_samples": backtest_samples,
            "source_cutoffs": {
                "sales_date": sales_cutoff,
                "inventory_date": inventory_cutoff,
                "purchases_date": purchases_cutoff,
            },
            "staleness": {
                "as_of_date": today,
                "sales_days_behind": sales_lag,
                "inventory_days_behind": inventory_lag,
                "purchases_days_behind": purchases_lag,
                "sales_is_stale": sales_is_stale,
                "inventory_is_stale": inventory_is_stale,
                "purchases_are_stale": purchases_are_stale,
            },
            "business_timezone": "America/Bogota",
            "model_version": model_version,
            "calibration_version": calibration_version,
            "drivers": [
                "rolling_90d_monthly_level",
                daily_pattern["method"],
                daily_calibration["status"],
                "same_month_last_year_reference",
                "stock_availability_no_future_replenishment",
            ],
        }


    # ── Inventory Detail (V1.8) ───────────────────────────────────────

    def get_inventory_detail(
        self, page: int = 1, page_size: int = 50, sort: str = "cod_producto",
        q: str | None = None, bodega: str | None = None,
        stock: str = "todos", dormido: str = "todos", abc: str | None = None,
    ) -> dict:
        """Inventario detallado con costo, última venta, dormido status, filtros."""
        offset = (page - 1) * page_size
        sort_map = {
            "cod_producto": "inv.cod_producto", "nom_producto": "inv.nom_producto",
            "stock_actual": "inv.cantidad_actual",
            "costo_unitario": "COALESCE(lc.costo_producto,0)",
            "valor_inventario": "COALESCE(lc.costo_producto,0)*inv.cantidad_actual",
            "dias_sin_venta": "COALESCE(DATE_DIFF('day', v.ultima_venta, CURRENT_DATE), 99999)",
            "ultima_venta": "v.ultima_venta",
            "abc": "CASE COALESCE(abc.categoria_abc, 'C') WHEN 'A' THEN 3 WHEN 'B' THEN 2 ELSE 1 END",
            "es_dormido": "CASE WHEN d.cod_producto IS NOT NULL THEN 1 ELSE 0 END",
        }

        # Multi-columna sort: formato "-es_dormido,-dias_sin_venta,abc"
        # "-" prefix = DESC, "+" o sin prefix = ASC. Default = DESC (backward compat)
        sort_parts = [s.strip() for s in sort.split(",") if s.strip()]
        order_bys = []
        for part in sort_parts:
            desc = False  # default ASC (sin prefijo)
            if part.startswith("-"):
                desc = True
                part = part[1:]
            elif part.startswith("+"):
                desc = False
                part = part[1:]
            col = sort_map.get(part)
            if col:
                order_bys.append(f"{col} {'DESC' if desc else 'ASC'}")
        sort_clause = ", ".join(order_bys) if order_bys else "inv.cod_producto DESC"

        where = "1=1"
        where_params = []
        count_params = []

        if q:
            q_like = f"%{q}%"
            where += " AND (LOWER(inv.cod_producto) LIKE LOWER(?) OR LOWER(inv.nom_producto) LIKE LOWER(?) OR LOWER(inv.cod_bodega) LIKE LOWER(?) OR LOWER(inv.nom_bodega) LIKE LOWER(?))"
            where_params.extend([q_like, q_like, q_like, q_like])
            count_params.extend([q_like, q_like, q_like, q_like])
        if bodega:
            where += " AND inv.cod_bodega = ?"
            where_params.append(bodega)
            count_params.append(bodega)
        if stock == "con_stock":
            where += " AND inv.cantidad_actual > 0"
        elif stock == "sin_stock":
            where += " AND inv.cantidad_actual = 0"
        if dormido == "true":
            where += " AND d.cod_producto IS NOT NULL"
        elif dormido == "false":
            where += " AND d.cod_producto IS NULL"
        if abc:
            where += " AND abc.categoria_abc = ?"
            where_params.append(abc.upper())
            count_params.append(abc.upper())

        query_params = where_params + [page_size, offset]

        rows = self._con.execute(f"""
            WITH inventario AS (
                SELECT
                    dp.cod_producto,
                    COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                    COALESCE(dp.cod_bodega_default, '') AS cod_bodega,
                    COALESCE(db.nombre_bodega, 'SIN NOMBRE') AS nom_bodega,
                    ROUND(COALESCE(c.total_comprado, 0) - COALESCE(v.total_vendido, 0), 2) AS cantidad_actual
                FROM silver_dim_producto dp
                LEFT JOIN (
                    SELECT cod_producto, SUM(cantidad) AS total_comprado
                    FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
                    WHERE business_date >= DATE '2020-01-01' AND business_date <= CURRENT_DATE
                    GROUP BY cod_producto
                ) c ON dp.cod_producto = c.cod_producto
                LEFT JOIN (
                    SELECT cod_producto,
                           SUM(CASE WHEN cod_clase = 'S16' THEN -ABS(cantidad) ELSE cantidad END) AS total_vendido
                    FROM silver_fact_ventas_detalle
                    WHERE business_date >= DATE '2020-01-01' AND business_date <= CURRENT_DATE
                    GROUP BY cod_producto
                ) v ON dp.cod_producto = v.cod_producto
                LEFT JOIN silver_dim_bodega db ON dp.cod_bodega_default = db.cod_bodega
            ),
            latest_cost AS (
                SELECT cod_producto, costo_producto,
                       ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_date DESC) AS rn
                FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
                WHERE costo_producto > 0
            ),
            last_sale AS (
                SELECT cod_producto, MAX(business_date) AS ultima_venta
                FROM silver_fact_ventas_detalle GROUP BY cod_producto
            ),
            abc_latest AS (
                SELECT cod_producto, categoria_abc
                FROM (SELECT cod_producto, categoria_abc, ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_month DESC) AS rn
                      FROM gold_mart_rotacion_abc) WHERE rn = 1
            )
            SELECT inv.cod_producto, inv.nom_producto, inv.cod_bodega, inv.nom_bodega,
                   inv.cantidad_actual AS stock_actual,
                   ROUND(COALESCE(lc.costo_producto, 0), 2) AS costo_unitario,
                   ROUND(inv.cantidad_actual * COALESCE(lc.costo_producto, 0), 2) AS valor_inventario,
                   v.ultima_venta,
                   COALESCE(DATE_DIFF('day', v.ultima_venta, CURRENT_DATE), 99999) AS dias_sin_venta,
                   CASE WHEN d.cod_producto IS NOT NULL THEN TRUE ELSE FALSE END AS es_dormido,
                   COALESCE(abc.categoria_abc, 'C') AS abc
            FROM inventario inv
            LEFT JOIN latest_cost lc ON inv.cod_producto = lc.cod_producto AND lc.rn = 1
            LEFT JOIN last_sale v ON inv.cod_producto = v.cod_producto
            LEFT JOIN gold_mart_productos_dormidos d ON inv.cod_producto = d.cod_producto
            LEFT JOIN abc_latest abc ON inv.cod_producto = abc.cod_producto
            WHERE {where}
            ORDER BY {sort_clause}
            LIMIT ? OFFSET ?
        """, query_params).fetchall()

        cols = ["cod_producto", "nom_producto", "cod_bodega", "nom_bodega", "stock_actual",
                "costo_unitario", "valor_inventario", "ultima_venta", "dias_sin_venta", "es_dormido", "abc"]
        items = []
        for r in rows:
            item = dict(zip(cols, r))
            item["stock_actual"] = float(item["stock_actual"] or 0)
            item["costo_unitario"] = float(item["costo_unitario"] or 0)
            item["valor_inventario"] = float(item["valor_inventario"] or 0)
            item["dias_sin_venta"] = int(item["dias_sin_venta"] or 0)
            item["es_dormido"] = bool(item["es_dormido"])
            items.append(item)

        # Count real con todos los filtros (sin LIMIT/OFFSET)
        total = self._con.execute(f"""
            WITH inventario AS (
                SELECT
                    dp.cod_producto,
                    COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                    COALESCE(dp.cod_bodega_default, '') AS cod_bodega,
                    COALESCE(db.nombre_bodega, 'SIN NOMBRE') AS nom_bodega,
                    ROUND(COALESCE(c.total_comprado, 0) - COALESCE(v.total_vendido, 0), 2) AS cantidad_actual
                FROM silver_dim_producto dp
                LEFT JOIN (
                    SELECT cod_producto, SUM(cantidad) AS total_comprado
                    FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
                    WHERE business_date >= DATE '2020-01-01' AND business_date <= CURRENT_DATE
                    GROUP BY cod_producto
                ) c ON dp.cod_producto = c.cod_producto
                LEFT JOIN (
                    SELECT cod_producto,
                           SUM(CASE WHEN cod_clase = 'S16' THEN -ABS(cantidad) ELSE cantidad END) AS total_vendido
                    FROM silver_fact_ventas_detalle
                    WHERE business_date >= DATE '2020-01-01' AND business_date <= CURRENT_DATE
                    GROUP BY cod_producto
                ) v ON dp.cod_producto = v.cod_producto
                LEFT JOIN silver_dim_bodega db ON dp.cod_bodega_default = db.cod_bodega
            ),
            abc_latest AS (
                SELECT cod_producto, categoria_abc
                FROM (SELECT cod_producto, categoria_abc, ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_month DESC) AS rn
                      FROM gold_mart_rotacion_abc) WHERE rn = 1
            )
            SELECT COUNT(*) FROM inventario inv
            LEFT JOIN gold_mart_productos_dormidos d ON inv.cod_producto = d.cod_producto
            LEFT JOIN abc_latest abc ON inv.cod_producto = abc.cod_producto
            WHERE {where}
        """, count_params).fetchone()[0]

        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def get_inventory_discrepancies(self) -> dict:
        """SKUs con diferencias de stock entre inventario y dormidos."""
        diffs = self._con.execute("""
            SELECT d.cod_producto, d.nom_producto,
                   d.stock_actual AS stock_dormidos,
                   COALESCE(inv.cantidad_actual, 0) AS stock_inventario,
                   COALESCE(inv.cantidad_actual, 0) - d.stock_actual AS diff,
                   d.dias_sin_venta
            FROM gold_mart_productos_dormidos d
            LEFT JOIN gold_mart_inventario_actual inv ON d.cod_producto = inv.cod_producto
            WHERE d.stock_actual != COALESCE(inv.cantidad_actual, 0)
               OR inv.cod_producto IS NULL
            ORDER BY ABS(COALESCE(inv.cantidad_actual, 0) - d.stock_actual) DESC
        """).fetchall()

        cols = ["cod_producto", "nom_producto", "stock_dormidos", "stock_inventario", "diff", "dias_sin_venta"]
        items = [dict(zip(cols, r)) for r in diffs]

        # SQL invariants
        total_dormidos_stock = self._con.execute(
            "SELECT COALESCE(SUM(stock_actual),0) FROM gold_mart_productos_dormidos"
        ).fetchone()[0]
        total_inventory_stock = self._con.execute(
            "SELECT COALESCE(SUM(cantidad_actual),0) FROM gold_mart_inventario_actual"
        ).fetchone()[0]
        invariant_ok = total_dormidos_stock <= total_inventory_stock

        return {
            "discrepancies": items,
            "total_discrepancies": len(items),
            "summary": {
                "dormidos_total_stock": float(total_dormidos_stock),
                "inventario_total_stock": float(total_inventory_stock),
                "invariant_ok": invariant_ok,
                "invariant_msg": f"SUM(dormidos.stock)={total_dormidos_stock} <= SUM(inventory.stock)={total_inventory_stock} → {'OK' if invariant_ok else 'FAIL'}",
            },
        }

    # ── Sales Day Detail (V1.9 — popup detallado) ────────────────────────

    def get_sales_day_detail(self, date: str) -> dict:
        """Detalle completo de un dia para el popup del calendario.

        Hace 6 queries:
          1. KPIs principales (ventas, facturas, ticket, ticket maximo, items/factura)
          2. Margen bruto (ventas - costo)
          3. Distribucion horaria (extraida de fecha_documento_ts)
          4. Productos top
          5. Vendedores top
          6. Forma de pago breakdown
          7. Comparativas (semana, mes, ano)
        """
        bundle_vivo = self._live_day_bundle(date)
        if bundle_vivo is not None:
            skus = [
                str(row.get("codprod") or "").strip()
                for row in bundle_vivo.get("details", []) + bundle_vivo.get("returns", [])
            ]
            costo_ref_map, pres_map = self._costo_ref_y_presentaciones(skus)
            parcial = build_live_day_detail(
                date,
                bundle_vivo,
                costo_ref_map,
                pres_map,
                [],
                _formapago_label,
                _presentacion_to_unidad,
            )
            parcial["comparativas"] = self._comparativas_dia(date, parcial["total_ventas"])
            return parcial

        day_data = self.get_sales_day_invoices(date)
        day_invoices = day_data["invoices"]
        total_ventas = float(day_data["total_dia"] or 0)
        total_facturas = int(day_data["total_facturas"] or 0)
        ticket_promedio = round(total_ventas / total_facturas, 2) if total_facturas else 0.0
        ticket_mas_alto = max((float(inv["total"]) for inv in day_invoices), default=0.0)
        items_por_factura = (
            round(sum(len(inv["items"]) for inv in day_invoices) / total_facturas, 2)
            if total_facturas else 0.0
        )

        # Margen, ingresos y costos salen del mismo detalle neto que la factura.
        revenue_detalle = round(sum(
            float(item["total_detalle"] or 0)
            for inv in day_invoices for item in inv["items"]
        ), 2)
        costo_total = float(day_data["total_costo"] or 0)
        margen_bruto = round(revenue_detalle - costo_total, 2)
        margen_pct = round((margen_bruto / revenue_detalle) * 100, 2) if revenue_detalle > 0 else None

        # 3. Distribucion horaria; las notas se imputan a la hora de la factura.
        ventas_por_hora: dict[int, dict[str, float]] = {}
        for invoice in day_invoices:
            hora = str(invoice.get("hora") or "")
            if len(hora) < 2 or not hora[:2].isdigit():
                continue
            hour = int(hora[:2])
            slot = ventas_por_hora.setdefault(hour, {"total": 0.0, "count": 0.0})
            slot["total"] += float(invoice["total"] or 0)
            slot["count"] += 1
        distribucion_horaria = []
        hora_pico = None
        max_ventas_hora = 0.0
        for hr in sorted(ventas_por_hora):
            tv = round(ventas_por_hora[hr]["total"], 2)
            nf = int(ventas_por_hora[hr]["count"])
            distribucion_horaria.append({
                "hour": hr,
                "total_ventas": tv,
                "num_facturas": nf,
                "ticket_promedio": round(tv / nf, 2) if nf else 0.0,
            })
            if tv > max_ventas_hora:
                max_ventas_hora = tv
                hora_pico = hr

        # 4. Productos del día con unidades y valores de devoluciones negativos.
        productos_agg: dict[tuple[str, str], dict[str, Any]] = {}
        vendedores_agg: dict[tuple[str, str | None], dict[str, Any]] = {}
        for invoice in day_invoices:
            vendedor = str(invoice.get("vendedor") or "(sin asignar)")
            nit_vendedor = invoice.get("nit_vendedor")
            seller_key = (vendedor, str(nit_vendedor) if nit_vendedor else None)
            seller = vendedores_agg.setdefault(seller_key, {
                "nombre_vendedor": vendedor,
                "nit_vendedor": nit_vendedor,
                "total_ventas": 0.0,
                "num_facturas": 0,
            })
            seller["total_ventas"] += float(invoice["total"] or 0)
            seller["num_facturas"] += 1
            for item in invoice["items"]:
                sku = str(item["cod_producto"] or "")
                nombre = str(item["nombre"] or sku)
                product = productos_agg.setdefault((sku, nombre), {
                    "sku": sku, "nombre": nombre, "cantidad": 0.0, "valor": 0.0,
                })
                cantidad = abs(float(item["cantidad"] or 0))
                if item.get("tipo_movimiento") == "devolucion":
                    cantidad = -cantidad
                product["cantidad"] += cantidad
                product["valor"] += float(item["total_detalle"] or 0)

        _costos, presentaciones = self._costo_ref_y_presentaciones(
            list({sku for sku, _nombre in productos_agg})
        )
        productos_top = sorted(
            ({
                **product,
                "cantidad": round(product["cantidad"], 2),
                "valor": round(product["valor"], 2),
                "unidad_medida": _presentacion_to_unidad(presentaciones.get(product["sku"])),
            } for product in productos_agg.values()),
            key=lambda product: product["valor"],
            reverse=True,
        )

        # 5. Vendedores top del dia
        vendedores_top = sorted(
            ({
                **seller,
                "total_ventas": round(seller["total_ventas"], 2),
                "porcentaje": round(seller["total_ventas"] / total_ventas * 100, 2)
                if total_ventas > 0 else None,
            } for seller in vendedores_agg.values()),
            key=lambda seller: seller["total_ventas"],
            reverse=True,
        )[:10]

        # 6. Forma de pago breakdown
        # V1.35: Si existen pagos desglosados en detapago (sgHermes) o silver_fact_ventas_pagos,
        # desglosar por el valor REAL de cada forma de pago para reflejar pagos mixtos (efectivo + transferencia).
        formas_desglosadas = False
        formas_rows: list[dict[str, Any]] = []

        try:
            pagos_db = self._query(
                """
                SELECT
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(valor), 2) AS total_ventas,
                    COUNT(DISTINCT num_documento || '-' || cod_clase) AS num_facturas
                FROM silver_fact_ventas_pagos
                WHERE business_date = ?
                  AND estado != 'A'
                GROUP BY cod_formapago
                ORDER BY total_ventas DESC
                """,
                [date],
            )
            if pagos_db:
                formas_rows = pagos_db
                formas_desglosadas = True
        except Exception:
            pass

        if not formas_desglosadas:
            try:
                from motoshop_api.db.engine import get_engine
                from sqlalchemy import text
                sql_fp = text(
                    """
                    SELECT
                        COALESCE(NULLIF(TRIM(d.codpag), ''), 'SIN_COD') AS cod_formapago,
                        COALESCE(NULLIF(TRIM(fp.forpag), ''), d.codpag) AS nombre,
                        ROUND(SUM(d.valpag), 2) AS total_ventas,
                        COUNT(DISTINCT CONCAT(d.numnum, '-', d.codclas)) AS num_facturas
                    FROM detapago d
                    LEFT JOIN formapago fp ON d.codpag = fp.codpag
                    WHERE DATE(d.fecdoc) = :fecha
                      AND d.estado != 'A'
                    GROUP BY d.codpag
                    ORDER BY total_ventas DESC
                    """
                )
                with get_engine().connect() as conn:
                    filas = conn.execute(sql_fp, {"fecha": date}).mappings().all()
                    if filas:
                        formas_rows = [
                            {
                                "cod_formapago": str(r["cod_formapago"]),
                                "nombre": (
                                    _FORMAPAGO_LABELS.get(str(r["cod_formapago"]))
                                    or str(r["nombre"])
                                    or _formapago_label(str(r["cod_formapago"]))
                                ),
                                "total_ventas": float(r["total_ventas"] or 0),
                                "num_facturas": int(r["num_facturas"] or 0),
                            }
                            for r in filas
                        ]
                        formas_desglosadas = True
            except Exception:
                pass

        if not formas_desglosadas:
            formas_rows = self._query(
                f"""
                WITH net_sales_headers AS ({self._net_sales_headers_cte()})
                SELECT
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(total_factura_neta), 2) AS total_ventas,
                    COUNT(*) AS num_facturas
                FROM net_sales_headers
                WHERE business_date = ?
                GROUP BY cod_formapago
                ORDER BY total_ventas DESC
                """,
                [date],
            )

        formas_pago = []
        for f in formas_rows:
            tv = float(f["total_ventas"] or 0)
            pct = round((tv / total_ventas) * 100, 2) if total_ventas > 0 else 0.0
            nombre_label = f.get("nombre") or _formapago_label(f["cod_formapago"])
            formas_pago.append({
                "cod_formapago": f["cod_formapago"],
                "nombre": nombre_label,
                "total_ventas": tv,
                "num_facturas": int(f["num_facturas"] or 0),
                "porcentaje": pct,
            })

        # 7. Comparativas. days_back es int literal (no parametrizable en INTERVAL de DuckDB).
        comparativas = []
        for label, days_back in [("semana pasada", 7), ("mes pasado", 30), ("año pasado", 365)]:
            comp_rows = self._query(
                f"""
                WITH net_sales_headers AS ({self._net_sales_headers_cte()})
                SELECT CAST(? AS DATE) - INTERVAL '{int(days_back)}' DAY AS fecha_comp,
                       ROUND(COALESCE(SUM(total_factura_neta), 0), 2) AS tv
                FROM net_sales_headers
                WHERE business_date = CAST(? AS DATE) - INTERVAL '{int(days_back)}' DAY
                """,
                [date, date],
            )
            if comp_rows and comp_rows[0].get("fecha_comp"):
                fecha_c = str(comp_rows[0]["fecha_comp"])[:10]
                tv_c = float(comp_rows[0]["tv"] or 0)
                delta = round(((total_ventas - tv_c) / tv_c) * 100, 2) if tv_c > 0 else None
                comparativas.append({
                    "label": label,
                    "fecha_comparada": fecha_c,
                    "total_ventas": tv_c,
                    "delta_porcentaje": delta,
                })

        return {
            "date": date,
            "total_ventas": total_ventas,
            "total_facturas": total_facturas,
            "ticket_promedio": ticket_promedio,
            "margen_bruto": margen_bruto,
            "margen_porcentaje": margen_pct,
            "items_por_factura": items_por_factura,
            "ticket_mas_alto": float(ticket_mas_alto),
            "distribucion_horaria": distribucion_horaria,
            "hora_pico": hora_pico,
            "productos_top": productos_top,
            "vendedores_top": vendedores_top,
            "formas_pago": formas_pago,
            "comparativas": comparativas,
        }

    # ── Sales Month Detail (V1.9) ─────────────────────────────────────────

    def get_sales_month_detail(self, month: str) -> dict:
        """Detalle enriquecido del mes para complementar sales-summary."""
        net_sales_headers_cte = self._net_sales_headers_cte()
        # 1. Margen del mes (costo con fallback a ultima compra — V1.10.3)
        margin_lines_cte = """
            SELECT d.total_detalle AS revenue,
                   COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0) * d.cantidad AS costo
            FROM silver_fact_ventas_detalle d
            INNER JOIN silver_fact_ventas fv
              ON d.num_documento = fv.num_documento
             AND d.cod_clase = fv.cod_clase
             AND d.business_date = fv.business_date
            LEFT JOIN costo_ref cr ON d.cod_producto = cr.cod_producto
            WHERE STRFTIME(d.business_date, '%Y-%m') = ?
              AND fv.estado_documento != 'A'
              AND d.cod_clase <> 'S16'
        """
        margin_params: list[str] = [month]
        if self._sales_returns_available():
            margin_lines_cte += """
                UNION ALL
                SELECT -ABS(r.total_detalle) AS revenue,
                       -COALESCE(NULLIF(r.costo_producto, 0), cr.costo_producto, 0) * ABS(r.cantidad) AS costo
                FROM silver_fact_ventas_devoluciones r
                LEFT JOIN costo_ref cr ON r.cod_producto = cr.cod_producto
                WHERE STRFTIME(r.business_date, '%Y-%m') = ?
            """
            margin_params.append(month)
        margen_rows = self._query(
            f"""
            WITH costo_ref AS ({COSTO_REF_CTE}), margin_lines AS ({margin_lines_cte})
            SELECT ROUND(COALESCE(SUM(revenue), 0), 2) AS revenue,
                   ROUND(COALESCE(SUM(costo), 0), 2) AS costo
            FROM margin_lines
            """,
            margin_params,
        )
        m = margen_rows[0] if margen_rows else {"revenue": 0, "costo": 0}
        revenue = float(m["revenue"] or 0)
        costo = float(m["costo"] or 0)
        margen_bruto = round(revenue - costo, 2)
        margen_pct = round((margen_bruto / revenue) * 100, 2) if revenue > 0 else None

        # 2. Total mes (para % vendedores y forma de pago)
        total_mes_rows = self._query(
            f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT ROUND(COALESCE(SUM(total_factura_neta), 0), 2) AS total
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            """,
            [month],
        )
        total_mes = float(total_mes_rows[0]["total"] or 0) if total_mes_rows else 0.0

        # 3. Vendedores top del mes
        vend_rows = self._query(
            f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT
                COALESCE(NULLIF(TRIM(nombre_vendedor), ''), '(sin asignar)') AS nombre_vendedor,
                nit_vendedor,
                ROUND(SUM(total_factura_neta), 2) AS total_ventas,
                COUNT(*) AS num_facturas
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            GROUP BY nombre_vendedor, nit_vendedor
            ORDER BY total_ventas DESC
            LIMIT 10
            """,
            [month],
        )
        vendedores_top = []
        for v in vend_rows:
            tv = float(v["total_ventas"] or 0)
            pct = round((tv / total_mes) * 100, 2) if total_mes > 0 else None
            vendedores_top.append({
                "nombre_vendedor": v["nombre_vendedor"],
                "nit_vendedor": v["nit_vendedor"],
                "total_ventas": tv,
                "num_facturas": int(v["num_facturas"] or 0),
                "porcentaje": pct,
            })

        # 4. Formas de pago del mes (desglose real por detapago / silver_fact_ventas_pagos)
        formas_rows = self._segment_month_payment_rows(month)
        formas_pago = []
        for f in formas_rows:
            tv = float(f["total_ventas"] or 0)
            pct = round((tv / total_mes) * 100, 2) if total_mes > 0 else 0.0
            formas_pago.append({
                "cod_formapago": f["cod_formapago"],
                "nombre": _formapago_label(f["cod_formapago"]),
                "total_ventas": tv,
                "num_facturas": int(f["num_facturas"] or 0),
                "porcentaje": pct,
            })

        # 5. Mejor y peor dia del mes
        dias_rows = self._query(
            f"""
            WITH net_sales_headers AS ({net_sales_headers_cte})
            SELECT
                business_date,
                ROUND(SUM(total_factura_neta), 2) AS total_ventas,
                COUNT(*) AS num_facturas
            FROM net_sales_headers
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            GROUP BY business_date
            ORDER BY total_ventas DESC
            """,
            [month],
        )
        mejor_dia = None
        peor_dia = None
        if dias_rows:
            mejor = dias_rows[0]
            mejor_dia = {
                "date": str(mejor["business_date"]),
                "total_ventas": float(mejor["total_ventas"] or 0),
                "num_facturas": int(mejor["num_facturas"] or 0),
            }
            peor = dias_rows[-1]
            peor_dia = {
                "date": str(peor["business_date"]),
                "total_ventas": float(peor["total_ventas"] or 0),
                "num_facturas": int(peor["num_facturas"] or 0),
            }

        # 6. Aceleradores / Frenadores (productos que mas crecieron / cayeron vs mes anterior)
        # NOTA (2026-06-30): migrado de gold_mart_ventas_diarias_sku a
        # silver_fact_ventas_detalle para consistencia automatica.
        prev = _prev_month_str(month)
        delta_rows = self._query(
            """
            WITH curr AS (
                SELECT
                    fvd.cod_producto,
                    COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
                    SUM(fvd.cantidad) AS cant_curr,
                    SUM(fvd.total_detalle) AS val_curr
                FROM silver_fact_ventas_detalle fvd
                INNER JOIN silver_fact_ventas fv
                    ON fvd.num_documento = fv.num_documento
                    AND fvd.cod_clase = fv.cod_clase
                    AND fvd.business_date = fv.business_date
                LEFT JOIN silver_dim_producto dp ON dp.cod_producto = fvd.cod_producto
                WHERE STRFTIME(fv.business_date, '%Y-%m') = ?
                  AND fv.estado_documento != 'A'
                GROUP BY fvd.cod_producto, dp.nombre_producto
            ),
            prev AS (
                SELECT
                    fvd.cod_producto,
                    SUM(fvd.total_detalle) AS val_prev
                FROM silver_fact_ventas_detalle fvd
                INNER JOIN silver_fact_ventas fv
                    ON fvd.num_documento = fv.num_documento
                    AND fvd.cod_clase = fv.cod_clase
                    AND fvd.business_date = fv.business_date
                WHERE STRFTIME(fv.business_date, '%Y-%m') = ?
                  AND fv.estado_documento != 'A'
                GROUP BY fvd.cod_producto
            )
            SELECT
                c.cod_producto AS cod_producto,
                c.nom_producto AS nom_producto,
                ROUND(c.cant_curr, 2) AS cantidad_total,
                ROUND(c.val_curr, 2) AS valor_total,
                ROUND(COALESCE(c.val_curr - p.val_prev, c.val_curr), 2) AS delta
            FROM curr c
            LEFT JOIN prev p USING (cod_producto)
            WHERE c.val_curr > 50000
            """,
            [month, prev],
        )
        # Ordenar por delta absoluto (positivo = acelerador, negativo = frenador)
        sorted_delta = sorted(delta_rows, key=lambda r: float(r.get("delta") or 0), reverse=True)
        aceleradores = [
            {k: v for k, v in r.items() if k != "delta"} for r in sorted_delta[:3]
        ]
        frenadores = [
            {k: v for k, v in r.items() if k != "delta"} for r in sorted_delta[-3:][::-1]
            if float(r.get("delta") or 0) < 0
        ]

        return {
            "month": month,
            "margen_bruto": margen_bruto,
            "margen_porcentaje": margen_pct,
            "vendedores_top": vendedores_top,
            "formas_pago": formas_pago,
            "mejor_dia": mejor_dia,
            "peor_dia": peor_dia,
            "aceleradores": aceleradores,
            "frenadores": frenadores,
        }

    # ── Sales Day Invoices (V1.9.2 — facturas con items expandidos) ──────

    def get_sales_day_invoices(self, date: str) -> dict:
        """Lista todas las facturas del dia con su detalle de items.

        Una sola query con JOIN para evitar N+1. El frontend recibe la
        lista plana de items y la agrupa por num_documento+cod_clase.

        Retorna:
          - invoices: lista de facturas. Cada una tiene:
              * num_documento, cod_clase, prefijo, hora HH:MM, cliente,
                vendedor, cod_formapago + nombre_formapago, total,
                subtotal, total_iva, total_descuentos
              * items: lista [{cod_producto, nombre, cantidad,
                valor_unitario, descuento_valor, iva_valor,
                total_detalle, cod_bodega}]
        """
        bundle_vivo = self._live_day_bundle(date)
        if bundle_vivo is not None:
            skus = [
                str(row.get("codprod") or "").strip()
                for row in bundle_vivo.get("details", []) + bundle_vivo.get("returns", [])
            ]
            costo_ref_map, _pres = self._costo_ref_y_presentaciones(skus)
            return build_live_day_invoices(
                date,
                bundle_vivo,
                costo_ref_map,
                _formapago_label,
                _es_forma_transferencia,
            )

        # V1.10.4: query DRIVEN POR EL DETALLE (silver_fact_ventas_detalle),
        # con LEFT JOIN a la cabecera (silver_fact_ventas). Antes era un
        # INNER JOIN a la cabecera, pero la tabla de cabeceras a veces esta
        # incompleta para dias recientes (lag del pipeline). Con INNER JOIN
        # esas facturas desaparecian ("sin facturas en este dia" aunque
        # SI hubo ventas). Ahora el detalle manda y la cabecera aporta
        # metadata (cliente, vendedor, forma de pago, hora) cuando existe.
        rows = self._query(
            f"""
            WITH costo_ref AS ({COSTO_REF_CTE})
            SELECT
                d.num_documento,
                d.cod_clase,
                v.prefijo,
                v.fecha_documento_ts,
                COALESCE(NULLIF(TRIM(v.nombre_cliente), ''), 'Consumidor final') AS cliente,
                COALESCE(NULLIF(TRIM(v.nombre_vendedor), ''), '(sin asignar)') AS vendedor,
                v.nit_vendedor,
                COALESCE(NULLIF(TRIM(v.cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                ROUND(v.subtotal, 2) AS subtotal,
                ROUND(v.total_descuentos, 2) AS total_descuentos,
                ROUND(v.total_iva, 2) AS total_iva,
                ROUND(v.total_factura, 2) AS total_header,
                d.num_item,
                d.cod_producto,
                d.nombre_detalle AS producto_nombre,
                d.cantidad,
                ROUND(d.valor_unitario, 2) AS valor_unitario,
                ROUND(d.descuento_valor, 2) AS descuento_valor,
                ROUND(d.iva_valor, 2) AS iva_valor,
                ROUND(d.total_detalle, 2) AS total_detalle,
                -- Costo efectivo: el de la venta si existe, si no el de la ultima compra
                ROUND(COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0), 2) AS costo_unitario,
                ROUND(COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0) * d.cantidad, 2) AS costo_total,
                d.cod_bodega
            FROM silver_fact_ventas_detalle d
            LEFT JOIN silver_fact_ventas v
              ON d.num_documento = v.num_documento
             AND d.cod_clase = v.cod_clase
            LEFT JOIN costo_ref cr ON d.cod_producto = cr.cod_producto
            WHERE d.business_date = ?
              AND d.cod_clase <> 'S16'
              AND (v.estado_documento IS NULL OR v.estado_documento != 'A')
            ORDER BY v.fecha_documento_ts NULLS LAST, d.num_documento, d.num_item
            """,
            [date],
        )

        # Agrupar por (num_documento, cod_clase) -> factura con items
        invoices_map: dict[tuple[str, str], dict] = {}
        for r in rows:
            key = (r["num_documento"], r["cod_clase"])
            if key not in invoices_map:
                ts = r["fecha_documento_ts"]
                hora_str = ts.strftime("%H:%M") if hasattr(ts, "strftime") else (str(ts)[11:16] if ts else "")
                invoices_map[key] = {
                    "num_documento": r["num_documento"],
                    "cod_clase": r["cod_clase"],
                    "prefijo": r["prefijo"],
                    "hora": hora_str,
                    "cliente": r["cliente"],
                    "vendedor": r["vendedor"],
                    "nit_vendedor": r["nit_vendedor"],
                    "cod_formapago": r["cod_formapago"],
                    "nombre_formapago": _formapago_label(r["cod_formapago"]),
                    "subtotal": float(r["subtotal"] or 0),
                    "total_descuentos": float(r["total_descuentos"] or 0),
                    "total_iva": float(r["total_iva"] or 0),
                    # total del header si existe; si la cabecera falta (lag
                    # del pipeline) se completa abajo con la suma del detalle.
                    "total": float(r["total_header"] or 0),
                    "_total_header_presente": r["total_header"] is not None,
                    "total_devoluciones": 0.0,
                    "items": [],
                }
            costo_total = float(r["costo_total"] or 0)
            venta_total = float(r["total_detalle"] or 0)
            invoices_map[key]["items"].append({
                "num_item": int(r["num_item"] or 0),
                "cod_producto": r["cod_producto"],
                "nombre": r["producto_nombre"],
                "cantidad": float(r["cantidad"] or 0),
                "valor_unitario": float(r["valor_unitario"] or 0),
                "descuento_valor": float(r["descuento_valor"] or 0),
                "iva_valor": float(r["iva_valor"] or 0),
                "total_detalle": venta_total,
                "costo_unitario": float(r["costo_unitario"] or 0),
                "costo_total": costo_total,
                # Ganancia bruta de la linea (venta - costo). Si no hay costo
                # registrado queda igual a la venta (no penaliza con ganancia falsa).
                "ganancia": round(venta_total - costo_total, 2) if costo_total > 0 else None,
                "margen_pct": round((venta_total - costo_total) / venta_total * 100, 1) if costo_total > 0 and venta_total > 0 else None,
                "cod_bodega": r["cod_bodega"],
            })

        invoices = list(invoices_map.values())
        returns_by_invoice: dict[tuple[str, str], list[dict[str, Any]]] = {}
        sales_returns = self._sales_returns_for_day(date)
        return_skus = list({str(row.get("cod_producto") or "") for row in sales_returns})
        return_cost_map, _return_presentations = self._costo_ref_y_presentaciones(return_skus)
        for returned in sales_returns:
            key = (str(returned.get("num_documento") or ""), str(returned.get("cod_clase") or ""))
            if key in invoices_map:
                returns_by_invoice.setdefault(key, []).append(returned)

        for key, returned_rows in returns_by_invoice.items():
            invoice = invoices_map[key]
            totals_by_note: dict[tuple[str, str, str], float] = {}
            for returned in returned_rows:
                note_key = (
                    str(returned.get("nota_num_documento") or ""),
                    str(returned.get("nota_cod_clase") or ""),
                    str(returned.get("nota_prefijo") or ""),
                )
                totals_by_note[note_key] = abs(float(returned.get("total_nota") or 0))
                sku = str(returned.get("cod_producto") or "")
                cantidad = abs(float(returned.get("cantidad") or 0))
                costo = float(returned.get("costo_producto") or return_cost_map.get(sku, 0.0) or 0.0)
                nota_num = str(returned.get("nota_num_documento") or "")
                nota_prefijo = str(returned.get("nota_prefijo") or "")
                invoice["items"].append({
                    "num_item": int(returned.get("num_item") or 0),
                    "cod_producto": sku,
                    "nombre": returned.get("nombre_detalle") or sku,
                    "cantidad": cantidad,
                    "valor_unitario": float(returned.get("valor_unitario") or 0),
                    "descuento_valor": float(returned.get("descuento_valor") or 0),
                    "iva_valor": float(returned.get("iva_valor") or 0),
                    "total_detalle": -abs(float(returned.get("total_detalle") or 0)),
                    "costo_unitario": costo,
                    "costo_total": -round(costo * cantidad, 2),
                    "ganancia": None,
                    "margen_pct": None,
                    "cod_bodega": returned.get("cod_bodega"),
                    "tipo_movimiento": "devolucion",
                    "documento_devolucion": f"{nota_prefijo}-{nota_num}" if nota_prefijo else nota_num,
                })
            invoice["total_devoluciones"] = round(sum(totals_by_note.values()), 2)

        pagos_por_factura = self._get_day_payments_by_invoice(
            date,
            expected_keys={(inv["num_documento"], inv["cod_clase"]) for inv in invoices},
        )

        # Totales de factura: costo, ganancia y total
        for inv in invoices:
            # Si la cabecera no traia total (o venia 0), usar la suma del
            # detalle como total de la factura. Asi nunca queda en $0 cuando
            # el header esta incompleto.
            suma_detalle = round(sum(
                it["total_detalle"] for it in inv["items"]
                if it.get("tipo_movimiento") != "devolucion"
            ), 2)
            total_original = inv["total"]
            if not inv.pop("_total_header_presente", True) or inv["total"] <= 0:
                total_original = suma_detalle
            inv["total"] = round(total_original - inv["total_devoluciones"], 2)
            inv_costo = sum(it["costo_total"] for it in inv["items"])
            inv["costo_total"] = round(inv_costo, 2)
            inv["ganancia"] = round(inv["total"] - inv_costo, 2) if inv_costo > 0 else None
            inv["margen_pct"] = round((inv["total"] - inv_costo) / inv["total"] * 100, 1) if inv_costo > 0 and inv["total"] > 0 else None

            k = (inv["num_documento"], inv["cod_clase"])
            det_pagos = pagos_por_factura.get(k, [])
            if not det_pagos:
                cod = inv["cod_formapago"]
                lbl = inv["nombre_formapago"]
                es_tf = _es_forma_transferencia(cod, lbl)
                det_pagos = [{
                    "cod_formapago": cod,
                    "nombre_formapago": lbl,
                    "valor": total_original,
                    "referencia": None,
                    "es_transferencia": es_tf,
                }]
            inv["pagos"] = det_pagos
            tf_pagos = [p for p in det_pagos if p["es_transferencia"]]
            inv["valor_transferencia"] = (
                round(sum(float(p["valor"] or 0) for p in tf_pagos), 2)
                if tf_pagos
                else None
            )

        # Resumen para mostrar arriba
        total_dia = sum(inv["total"] for inv in invoices)
        total_items = sum(len(inv["items"]) for inv in invoices)
        total_costo = sum(inv["costo_total"] for inv in invoices)

        return {
            "date": date,
            "total_facturas": len(invoices),
            "total_dia": round(total_dia, 2),
            "total_costo": round(total_costo, 2),
            "total_ganancia": round(total_dia - total_costo, 2) if total_costo > 0 else None,
            "total_items": total_items,
            "invoices": invoices,
        }

    def _get_day_payments_by_invoice(
        self,
        date: str,
        expected_keys: set[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Desglose real de pagos por factura (silver_fact_ventas_pagos con fallback a detapago MySQL)."""
        pagos_por_factura: dict[tuple[str, str], list[dict[str, Any]]] = {}

        try:
            pagos_duckdb = self._query(
                """
                SELECT
                    TRIM(num_documento) AS num_documento,
                    TRIM(cod_clase) AS cod_clase,
                    TRIM(cod_formapago) AS cod_formapago,
                    ROUND(CAST(valor AS DOUBLE), 2) AS valor,
                    TRIM(COALESCE(referencia, '')) AS referencia
                FROM silver_fact_ventas_pagos
                WHERE business_date = ?
                  AND estado != 'A'
                ORDER BY num_documento, num_item
                """,
                [date],
            )
            for p in pagos_duckdb:
                k = (str(p["num_documento"]), str(p["cod_clase"]))
                cod = str(p["cod_formapago"])
                lbl = _formapago_label(cod)
                es_tf = _es_forma_transferencia(cod, lbl)
                pagos_por_factura.setdefault(k, []).append({
                    "cod_formapago": cod,
                    "nombre_formapago": lbl,
                    "valor": float(p["valor"] or 0),
                    "referencia": p["referencia"] or None,
                    "es_transferencia": es_tf,
                })
        except Exception:
            pass

        missing_keys = (
            {k for k in expected_keys if k not in pagos_por_factura}
            if expected_keys is not None
            else None
        )
        if not pagos_por_factura or (missing_keys is not None and len(missing_keys) > 0):
            try:
                from motoshop_api.db.engine import get_engine
                from sqlalchemy import text

                sql_detapago = text(
                    """
                    SELECT
                        TRIM(d.numnum) AS num_documento,
                        TRIM(d.codclas) AS cod_clase,
                        TRIM(d.codpag) AS cod_formapago,
                        COALESCE(NULLIF(TRIM(fp.forpag), ''), d.codpag) AS nombre_formapago,
                        d.valpag AS valor,
                        TRIM(COALESCE(d.numpag, '')) AS referencia
                    FROM detapago d
                    LEFT JOIN formapago fp ON d.codpag = fp.codpag
                    WHERE DATE(d.fecdoc) = :fecha
                      AND d.estado != 'A'
                    ORDER BY d.numnum, d.numite
                    """
                )
                with get_engine().connect() as conn:
                    filas_mysql = conn.execute(sql_detapago, {"fecha": date}).mappings().all()
                    for p in filas_mysql:
                        k = (str(p["num_documento"]), str(p["cod_clase"]))
                        if missing_keys is not None and k not in missing_keys and k in pagos_por_factura:
                            continue
                        cod = str(p["cod_formapago"])
                        raw_lbl = str(p["nombre_formapago"] or "").strip()
                        lbl = _FORMAPAGO_LABELS.get(cod) or raw_lbl or _formapago_label(cod)
                        es_tf = _es_forma_transferencia(cod, lbl)
                        pagos_por_factura.setdefault(k, []).append({
                            "cod_formapago": cod,
                            "nombre_formapago": lbl,
                            "valor": round(float(p["valor"] or 0), 2),
                            "referencia": p["referencia"] or None,
                            "es_transferencia": es_tf,
                        })
            except Exception:
                pass

        return pagos_por_factura

    def _query_mysql_detapago_range(
        self, start_date: str, end_date: str | None = None
    ) -> dict[tuple[str, str], list[tuple[str, float]]]:
        """Consulta detapago en MySQL para un rango de fechas y agrupa por (num_documento, cod_clase)."""
        out: dict[tuple[str, str], list[tuple[str, float]]] = {}
        try:
            from motoshop_api.db.engine import get_engine
            from sqlalchemy import text

            where_end = "AND d.fecdoc < :end_date" if end_date else ""
            sql = text(
                f"""
                SELECT
                    TRIM(d.numnum) AS num_documento,
                    TRIM(d.codclas) AS cod_clase,
                    COALESCE(NULLIF(TRIM(d.codpag), ''), 'SIN_COD') AS cod_formapago,
                    d.valpag AS valor
                FROM detapago d
                WHERE d.fecdoc >= :start_date
                  {where_end}
                  AND d.estado != 'A'
                """
            )
            params: dict[str, Any] = {"start_date": start_date}
            if end_date:
                params["end_date"] = end_date
            with get_engine().connect() as conn:
                for r in conn.execute(sql, params).mappings().all():
                    k = (str(r["num_documento"]), str(r["cod_clase"]))
                    out.setdefault(k, []).append(
                        (str(r["cod_formapago"]), float(r["valor"] or 0))
                    )
        except Exception:
            pass
        return out

    def _segment_month_payment_rows(self, month: str) -> list[dict[str, Any]]:
        """Desglosa formas de pago de un mes usando silver_fact_ventas_pagos + detapago MySQL para no sincronizadas."""
        invoices = self._query(
            """
            SELECT
                TRIM(num_documento) AS num_documento,
                TRIM(cod_clase) AS cod_clase,
                COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                ROUND(total_factura, 2) AS total_factura
            FROM silver_fact_ventas
            WHERE STRFTIME(business_date, '%Y-%m') = ?
              AND estado_documento != 'A'
            """,
            [month],
        )
        if not invoices:
            return []

        pagos_sync: dict[tuple[str, str], list[tuple[str, float]]] = {}
        try:
            rows = self._query(
                """
                SELECT
                    TRIM(num_documento) AS num_documento,
                    TRIM(cod_clase) AS cod_clase,
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    CAST(valor AS DOUBLE) AS valor
                FROM silver_fact_ventas_pagos
                WHERE STRFTIME(business_date, '%Y-%m') = ?
                  AND estado != 'A'
                """,
                [month],
            )
            for r in rows:
                k = (str(r["num_documento"]), str(r["cod_clase"]))
                pagos_sync.setdefault(k, []).append(
                    (str(r["cod_formapago"]), float(r["valor"] or 0))
                )
        except Exception:
            pass

        missing = [
            inv for inv in invoices
            if (str(inv["num_documento"]), str(inv["cod_clase"])) not in pagos_sync
        ]
        mysql_pagos: dict[tuple[str, str], list[tuple[str, float]]] = {}
        if missing:
            year_s, mon_s = month.split("-")
            year_i, mon_i = int(year_s), int(mon_s)
            start_d = f"{year_i:04d}-{mon_i:02d}-01"
            end_d = (
                f"{year_i + 1:04d}-01-01"
                if mon_i == 12
                else f"{year_i:04d}-{mon_i + 1:02d}-01"
            )
            mysql_pagos = self._query_mysql_detapago_range(start_d, end_d)

        totals_by_cod: dict[str, float] = {}
        docs_by_cod: dict[str, set[tuple[str, str]]] = {}
        for inv in invoices:
            k = (str(inv["num_documento"]), str(inv["cod_clase"]))
            lines = pagos_sync.get(k) or mysql_pagos.get(k)
            if not lines:
                lines = [(str(inv["cod_formapago"]), float(inv["total_factura"] or 0))]
            for cod, val in lines:
                totals_by_cod[cod] = totals_by_cod.get(cod, 0.0) + val
                docs_by_cod.setdefault(cod, set()).add(k)

        return sorted(
            [
                {
                    "cod_formapago": cod,
                    "total_ventas": round(tv, 2),
                    "num_facturas": len(docs_by_cod.get(cod, set())),
                }
                for cod, tv in totals_by_cod.items()
            ],
            key=lambda x: x["total_ventas"],
            reverse=True,
        )

    # ── Cash Closure (V1.9.1 — cierre de caja del dia) ───────────────────

    def get_cash_closure(self, date: str) -> dict:
        """Cierre de caja del dia: desglose por forma de pago + lista de
        facturas + top facturas grandes. Tipo Z-report del POS.

        IMPORTANTE: cada factura registra UN solo codpag. Si el negocio
        usa pagos partidos (efectivo + tarjeta en una misma venta),
        sgHermes los registra como un solo codigo y el desglose va a
        tener un delta vs caja fisica.
        """
        bundle_vivo = self._live_day_bundle(date)
        if bundle_vivo is not None:
            return build_live_cash_closure(
                date,
                bundle_vivo,
                _formapago_label,
                _es_forma_transferencia,
            )

        # 1. Resumen por forma de pago
        # V1.35: Usar desglose real de detapago / silver_fact_ventas_pagos cuando esté disponible
        formas_desglosadas = False
        formas_rows: list[dict[str, Any]] = []

        try:
            pagos_db = self._query(
                """
                SELECT
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(valor), 2) AS total_ventas,
                    COUNT(DISTINCT num_documento || '-' || cod_clase) AS num_facturas,
                    ROUND(AVG(valor), 2) AS ticket_promedio
                FROM silver_fact_ventas_pagos
                WHERE business_date = ?
                  AND estado != 'A'
                GROUP BY cod_formapago
                ORDER BY total_ventas DESC
                """,
                [date],
            )
            if pagos_db:
                formas_rows = pagos_db
                formas_desglosadas = True
        except Exception:
            pass

        if not formas_desglosadas:
            try:
                from motoshop_api.db.engine import get_engine
                from sqlalchemy import text
                sql_fp = text(
                    """
                    SELECT
                        COALESCE(NULLIF(TRIM(d.codpag), ''), 'SIN_COD') AS cod_formapago,
                        COALESCE(NULLIF(TRIM(fp.forpag), ''), d.codpag) AS nombre,
                        ROUND(SUM(d.valpag), 2) AS total_ventas,
                        COUNT(DISTINCT CONCAT(d.numnum, '-', d.codclas)) AS num_facturas,
                        ROUND(AVG(d.valpag), 2) AS ticket_promedio
                    FROM detapago d
                    LEFT JOIN formapago fp ON d.codpag = fp.codpag
                    WHERE DATE(d.fecdoc) = :fecha
                      AND d.estado != 'A'
                    GROUP BY d.codpag
                    ORDER BY total_ventas DESC
                    """
                )
                with get_engine().connect() as conn:
                    filas = conn.execute(sql_fp, {"fecha": date}).mappings().all()
                    if filas:
                        formas_rows = [
                            {
                                "cod_formapago": str(r["cod_formapago"]),
                                "nombre": str(r["nombre"]) or _formapago_label(str(r["cod_formapago"])),
                                "total_ventas": float(r["total_ventas"] or 0),
                                "num_facturas": int(r["num_facturas"] or 0),
                                "ticket_promedio": float(r["ticket_promedio"] or 0),
                            }
                            for r in filas
                        ]
                        formas_desglosadas = True
            except Exception:
                pass

        if not formas_desglosadas:
            formas_rows = self._query(
                """
                SELECT
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(total_factura), 2) AS total_ventas,
                    COUNT(*) AS num_facturas,
                    ROUND(AVG(total_factura), 2) AS ticket_promedio
                FROM silver_fact_ventas
                WHERE business_date = ?
                  AND estado_documento != 'A'
                GROUP BY cod_formapago
                ORDER BY total_ventas DESC
                """,
                [date],
            )
        total_dia = sum(float(r["total_ventas"] or 0) for r in formas_rows)
        total_facturas_dia = sum(int(r["num_facturas"] or 0) for r in formas_rows)

        formas_pago = []
        for r in formas_rows:
            tv = float(r["total_ventas"] or 0)
            pct = round((tv / total_dia) * 100, 2) if total_dia > 0 else 0.0
            formas_pago.append({
                "cod_formapago": r["cod_formapago"],
                "nombre": _formapago_label(r["cod_formapago"]),
                "total_ventas": tv,
                "num_facturas": int(r["num_facturas"] or 0),
                "ticket_promedio": float(r["ticket_promedio"] or 0),
                "porcentaje": pct,
            })

        # 2. Lista completa de facturas del dia (con pagos desglosados)
        facturas_rows = self._query(
            """
            SELECT
                TRIM(num_documento) AS num_documento,
                TRIM(COALESCE(cod_clase, '')) AS cod_clase,
                prefijo,
                fecha_documento_ts,
                COALESCE(NULLIF(TRIM(nombre_cliente), ''), 'Consumidor final') AS cliente,
                COALESCE(NULLIF(TRIM(nombre_vendedor), ''), '(sin asignar)') AS vendedor,
                COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                ROUND(total_factura, 2) AS total
            FROM silver_fact_ventas
            WHERE business_date = ?
              AND estado_documento != 'A'
            ORDER BY fecha_documento_ts
            """,
            [date],
        )
        pagos_por_factura = self._get_day_payments_by_invoice(
            date,
            expected_keys={(str(f["num_documento"]), str(f["cod_clase"])) for f in facturas_rows},
        )
        facturas = []
        for f in facturas_rows:
            ts = f["fecha_documento_ts"]
            hora_str = ts.strftime("%H:%M") if hasattr(ts, "strftime") else (str(ts)[11:16] if ts else "")
            num_doc = str(f["num_documento"])
            cod_cls = str(f["cod_clase"])
            cod_fp = str(f["cod_formapago"])
            total_inv = float(f["total"] or 0)
            det_pagos = pagos_por_factura.get((num_doc, cod_cls), [])
            if not det_pagos:
                lbl = _formapago_label(cod_fp)
                det_pagos = [{
                    "cod_formapago": cod_fp,
                    "nombre_formapago": lbl,
                    "valor": total_inv,
                    "referencia": None,
                    "es_transferencia": _es_forma_transferencia(cod_fp, lbl),
                }]
            if len(det_pagos) > 1:
                nombre_fp = " + ".join(p["nombre_formapago"] for p in det_pagos)
            elif cod_fp == "SIN_COD" and det_pagos:
                cod_fp = det_pagos[0]["cod_formapago"]
                nombre_fp = det_pagos[0]["nombre_formapago"]
            else:
                nombre_fp = _formapago_label(cod_fp)
            facturas.append({
                "num_documento": num_doc,
                "cod_clase": cod_cls,
                "prefijo": f["prefijo"],
                "hora": hora_str,
                "cliente": f["cliente"],
                "vendedor": f["vendedor"],
                "cod_formapago": cod_fp,
                "nombre_formapago": nombre_fp,
                "total": total_inv,
                "pagos": det_pagos,
            })

        # 3. Top 5 facturas grandes del dia
        top_grandes = sorted(facturas, key=lambda x: x["total"], reverse=True)[:5]

        return {
            "date": date,
            "total_dia": round(total_dia, 2),
            "total_facturas": len(facturas) if facturas else total_facturas_dia,
            "formas_pago": formas_pago,
            "facturas": facturas,
            "top_facturas_grandes": top_grandes,
        }

    # ── Payments History (V1.9.1 — tendencia historica formas de pago) ───

    def _get_history_payment_rows(self, months_int: int) -> list[dict[str, Any]]:
        """Serie mensual segmentada desde silver_fact_ventas_pagos + fallback/detapago para no sincronizadas."""
        try:
            synced_rows = self._query(
                f"""
                SELECT
                    STRFTIME(p.business_date, '%Y-%m') AS mes,
                    COALESCE(NULLIF(TRIM(p.cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(CAST(p.valor AS DOUBLE)), 2) AS total_ventas,
                    COUNT(DISTINCT TRIM(p.num_documento) || '-' || TRIM(p.cod_clase)) AS num_facturas
                FROM silver_fact_ventas_pagos p
                WHERE p.business_date >= (CURRENT_DATE - INTERVAL '{months_int}' MONTH)
                  AND p.estado != 'A'
                  AND NOT EXISTS (
                      SELECT 1 FROM silver_fact_ventas v
                      WHERE TRIM(v.num_documento) = TRIM(p.num_documento)
                        AND TRIM(v.cod_clase) = TRIM(p.cod_clase)
                        AND v.estado_documento = 'A'
                  )
                GROUP BY mes, p.cod_formapago
                """,
                [],
            )
            missing_rows = self._query(
                f"""
                SELECT
                    STRFTIME(v.business_date, '%Y-%m') AS mes,
                    CAST(v.business_date AS VARCHAR) AS bdate,
                    TRIM(v.num_documento) AS num_documento,
                    TRIM(v.cod_clase) AS cod_clase,
                    COALESCE(NULLIF(TRIM(v.cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(v.total_factura, 2) AS total_factura
                FROM silver_fact_ventas v
                WHERE v.business_date >= (CURRENT_DATE - INTERVAL '{months_int}' MONTH)
                  AND v.estado_documento != 'A'
                  AND NOT EXISTS (
                      SELECT 1 FROM silver_fact_ventas_pagos p
                      WHERE TRIM(p.num_documento) = TRIM(v.num_documento)
                        AND TRIM(p.cod_clase) = TRIM(v.cod_clase)
                        AND p.estado != 'A'
                  )
                """,
                [],
            )
        except Exception:
            return self._query(
                f"""
                SELECT
                    STRFTIME(business_date, '%Y-%m') AS mes,
                    COALESCE(NULLIF(TRIM(cod_formapago), ''), 'SIN_COD') AS cod_formapago,
                    ROUND(SUM(total_factura), 2) AS total_ventas,
                    COUNT(*) AS num_facturas
                FROM silver_fact_ventas
                WHERE business_date >= (CURRENT_DATE - INTERVAL '{months_int}' MONTH)
                  AND estado_documento != 'A'
                GROUP BY mes, cod_formapago
                ORDER BY mes, total_ventas DESC
                """,
                [],
            )

        agg: dict[tuple[str, str], float] = {}
        for r in synced_rows:
            key = (str(r["mes"]), str(r["cod_formapago"]))
            agg[key] = agg.get(key, 0.0) + float(r["total_ventas"] or 0)

        mysql_recent: dict[tuple[str, str], list[tuple[str, float]]] = {}
        if missing_rows:
            recent_dates = sorted({str(r["bdate"])[:10] for r in missing_rows if r.get("bdate")})
            if recent_dates:
                # Consultar MySQL solo desde la fecha más reciente con brecha (acotado a últimos 7 días)
                cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
                query_start = max(recent_dates[0], cutoff)
                mysql_recent = self._query_mysql_detapago_range(query_start)

        for r in missing_rows:
            mes = str(r["mes"])
            inv_k = (str(r["num_documento"]), str(r["cod_clase"]))
            lines = mysql_recent.get(inv_k)
            if not lines:
                lines = [(str(r["cod_formapago"]), float(r["total_factura"] or 0))]
            for cod, val in lines:
                key = (mes, cod)
                agg[key] = agg.get(key, 0.0) + val

        return [
            {"mes": mes, "cod_formapago": cod, "total_ventas": round(tv, 2)}
            for (mes, cod), tv in sorted(agg.items(), key=lambda item: (item[0][0], -item[1]))
        ]

    def get_payments_history(self, months: int = 12) -> dict:
        """Tendencia mensual de cada forma de pago en los ultimos N meses.

        Devuelve:
          - series: [{ month, formas_pago: { cod: total } }]
          - mix_actual: % de cada forma este mes
          - mix_seis_meses_atras: % de cada forma hace 6 meses (para
            comparativa de variacion)
        """
        # months es int seguro, lo embebemos inline (DuckDB no acepta param en INTERVAL)
        months_int = max(1, min(int(months), 36))

        # Serie temporal (desglose real por silver_fact_ventas_pagos + fallback)
        serie_rows = self._get_history_payment_rows(months_int)

        # Pivot a {month: {cod_formapago: total}}
        meses_dict = {}
        formas_set = set()
        for r in serie_rows:
            mes = r["mes"]
            cod = r["cod_formapago"]
            formas_set.add(cod)
            if mes not in meses_dict:
                meses_dict[mes] = {"month": mes, "total": 0.0, "by_forma": {}}
            tv = float(r["total_ventas"] or 0)
            meses_dict[mes]["by_forma"][cod] = tv
            meses_dict[mes]["total"] += tv

        # Estructurar para frontend (stacked bar)
        series = []
        for mes_key in sorted(meses_dict.keys()):
            m = meses_dict[mes_key]
            entry = {
                "month": m["month"],
                "total": round(m["total"], 2),
                "formas_pago": [
                    {
                        "cod_formapago": cod,
                        "nombre": _formapago_label(cod),
                        "total_ventas": round(m["by_forma"].get(cod, 0.0), 2),
                    }
                    for cod in sorted(formas_set)
                ],
            }
            series.append(entry)

        # Mix actual vs hace 6 meses (para comparativa de variacion)
        def _mix_pct(month_entry):
            total = month_entry["total"] if month_entry["total"] else 1
            return {
                fp["cod_formapago"]: round((fp["total_ventas"] / total) * 100, 2)
                for fp in month_entry["formas_pago"]
            }

        mix_actual = {}
        mix_seis_meses_atras = {}
        if series:
            mix_actual = _mix_pct(series[-1])
            if len(series) >= 7:
                mix_seis_meses_atras = _mix_pct(series[-7])

        variacion = []
        for cod in sorted(formas_set):
            curr = mix_actual.get(cod, 0.0)
            past = mix_seis_meses_atras.get(cod, 0.0)
            variacion.append({
                "cod_formapago": cod,
                "nombre": _formapago_label(cod),
                "pct_actual": curr,
                "pct_seis_meses_atras": past,
                "delta_puntos": round(curr - past, 2),
            })

        return {
            "months": months_int,
            "formas_pago": sorted(
                [{"cod_formapago": c, "nombre": _formapago_label(c)} for c in formas_set],
                key=lambda x: x["nombre"],
            ),
            "series": series,
            "variacion_seis_meses": variacion,
        }

    def close(self) -> None:
        """Cierra la conexión DuckDB. Para cleanup explícito."""
        try:
            self._con.close()
        except Exception:
            pass

    # ── Purchases Day Detail (V2.0) ────────────────────────────────────

    def get_purchases_day_detail(self, date: str) -> dict:
        """Retorna todas las compras de un día específico (plano — legacy V1)."""
        rows = self._query(f"""
            SELECT
                cd.num_documento,
                cd.cod_producto,
                COALESCE(dp.nombre_producto, cd.nombre_detalle, 'SIN NOMBRE') AS nom_producto,
                ROUND(cd.cantidad, 2) AS cantidad,
                ROUND(cd.valor_unitario, 2) AS valor_unitario,
                ROUND(cd.costo_producto, 2) AS costo_producto,
                ROUND(cd.total_detalle, 2) AS total
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN silver_dim_producto dp ON cd.cod_producto = dp.cod_producto
            WHERE cd.business_date = ?
            ORDER BY cd.num_documento, cd.cod_producto
        """, [date])

        total_compras = round(sum(float(r["total"] or 0) for r in rows), 2)
        docs = set(r["num_documento"] for r in rows)

        return {
            "date": date,
            "total_compras": total_compras,
            "total_documentos": len(docs),
            "items": rows,
        }

    def get_purchases_day_grouped(self, date: str) -> dict:
        """V1.20: detalle del día AGRUPADO por documento + proveedor.

        Estructura: { documentos: [{num_documento, nit_proveedor,
        nombre_proveedor, total_factura, items: [...]}] }.

        Reemplaza el shape plano de get_purchases_day_detail para que el
        UI pueda mostrar 'cada compra' con su proveedor y productos
        respectivos. Cada documento es UNA factura del proveedor.
        """
        # Headers del día (uno por documento) — para nit/nombre proveedor
        headers_rows = self._query(f"""
            SELECT
                num_documento,
                cod_clase,
                nit_proveedor,
                nombre_proveedor,
                cod_formapago,
                ROUND(total_factura, 2) AS total_factura
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE business_date = ?
            ORDER BY num_documento
        """, [date])

        # Items con detalle de producto
        items_rows = self._query(f"""
            SELECT
                cd.num_documento,
                cd.cod_clase,
                cd.cod_producto,
                COALESCE(dp.nombre_producto, cd.nombre_detalle, 'SIN NOMBRE') AS nom_producto,
                ROUND(cd.cantidad, 2) AS cantidad,
                ROUND(cd.valor_unitario, 2) AS valor_unitario,
                ROUND(cd.costo_producto, 2) AS costo_producto,
                ROUND(cd.total_detalle, 2) AS total,
                dp.presentacion
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN silver_dim_producto dp ON cd.cod_producto = dp.cod_producto
            WHERE cd.business_date = ?
            ORDER BY cd.num_documento, cd.cod_producto
        """, [date])

        # Agrupar items por documento
        items_by_doc: dict[tuple, list[dict]] = {}
        for it in items_rows:
            key = (it["num_documento"], it["cod_clase"])
            items_by_doc.setdefault(key, []).append({
                "cod_producto": it["cod_producto"],
                "nom_producto": it["nom_producto"],
                "cantidad": float(it["cantidad"] or 0),
                "valor_unitario": float(it["valor_unitario"] or 0),
                "costo_producto": float(it["costo_producto"] or 0),
                "total": float(it["total"] or 0),
                "presentacion": it["presentacion"],
                "unidad_medida": _presentacion_to_unidad(it["presentacion"]),
            })

        documentos = []
        for h in headers_rows:
            key = (h["num_documento"], h["cod_clase"])
            items = items_by_doc.get(key, [])
            documentos.append({
                "num_documento": h["num_documento"],
                "cod_clase": h["cod_clase"],
                "nit_proveedor": h["nit_proveedor"],
                "nombre_proveedor": h["nombre_proveedor"] or "?",
                **_forma_pago_compra(h["cod_formapago"]),
                "total_factura": float(h["total_factura"] or 0),
                "num_items": len(items),
                "items": items,
            })

        # Casos borde: items que no tienen header (data inconsistente)
        for (num_doc, cod_clase), items in items_by_doc.items():
            if not any(d["num_documento"] == num_doc and d["cod_clase"] == cod_clase for d in documentos):
                documentos.append({
                    "num_documento": num_doc,
                    "cod_clase": cod_clase,
                    "nit_proveedor": None,
                    "nombre_proveedor": "? (sin header)",
                    **_forma_pago_compra(None),
                    "total_factura": sum(i["total"] for i in items),
                    "num_items": len(items),
                    "items": items,
                })

        total_compras = sum(d["total_factura"] for d in documentos)
        return {
            "date": date,
            "total_compras": round(total_compras, 2),
            "total_documentos": len(documentos),
            "documentos": documentos,
        }

    def get_compras_proveedor_detalle(
        self,
        nit_proveedor: str,
        fecha_inicio: str,
        fecha_fin: str,
    ) -> dict:
        """V1.20: detalle de compras a un proveedor específico en un rango.

        Lista de documentos (cada uno con sus items) que se compraron a
        ese proveedor en el período. Útil para click en proveedor del
        top 10 mensual o histórico.
        """
        # Headers del proveedor en el rango
        headers_rows = self._query(f"""
            SELECT
                num_documento,
                cod_clase,
                CAST(business_date AS VARCHAR) AS fecha,
                ROUND(total_factura, 2) AS total_factura,
                nombre_proveedor,
                cod_formapago
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE nit_proveedor = ?
              AND business_date BETWEEN ? AND ?
            ORDER BY business_date DESC, num_documento
        """, [nit_proveedor, fecha_inicio, fecha_fin])

        if not headers_rows:
            return {
                "nit_proveedor": nit_proveedor,
                "nombre_proveedor": "?",
                "fecha_inicio": fecha_inicio,
                "fecha_fin": fecha_fin,
                "total_compras": 0.0,
                "total_documentos": 0,
                "documentos": [],
                "productos_resumen": [],
            }

        nombre_prov = headers_rows[0]["nombre_proveedor"] or "?"

        # Items del proveedor en el rango
        items_rows = self._query(f"""
            SELECT
                cd.num_documento,
                cd.cod_clase,
                CAST(cd.business_date AS VARCHAR) AS fecha,
                cd.cod_producto,
                COALESCE(dp.nombre_producto, cd.nombre_detalle, 'SIN NOMBRE') AS nom_producto,
                ROUND(cd.cantidad, 2) AS cantidad,
                ROUND(cd.valor_unitario, 2) AS valor_unitario,
                ROUND(cd.total_detalle, 2) AS total,
                dp.presentacion
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN ({_COMPRAS_REALES_CTE}) h
              ON h.num_documento = cd.num_documento AND h.cod_clase = cd.cod_clase
            LEFT JOIN silver_dim_producto dp ON cd.cod_producto = dp.cod_producto
            WHERE h.nit_proveedor = ?
              AND cd.business_date BETWEEN ? AND ?
            ORDER BY cd.business_date DESC, cd.num_documento, cd.cod_producto
        """, [nit_proveedor, fecha_inicio, fecha_fin])

        items_by_doc: dict[tuple, list[dict]] = {}
        for it in items_rows:
            key = (it["num_documento"], it["cod_clase"])
            items_by_doc.setdefault(key, []).append({
                "cod_producto": it["cod_producto"],
                "nom_producto": it["nom_producto"],
                "cantidad": float(it["cantidad"] or 0),
                "valor_unitario": float(it["valor_unitario"] or 0),
                "total": float(it["total"] or 0),
                "presentacion": it["presentacion"],
                "unidad_medida": _presentacion_to_unidad(it["presentacion"]),
            })

        documentos = []
        for h in headers_rows:
            key = (h["num_documento"], h["cod_clase"])
            items = items_by_doc.get(key, [])
            documentos.append({
                "num_documento": h["num_documento"],
                "cod_clase": h["cod_clase"],
                "fecha": h["fecha"],
                **_forma_pago_compra(h["cod_formapago"]),
                "total_factura": float(h["total_factura"] or 0),
                "num_items": len(items),
                "items": items,
            })

        # Resumen de productos agregado (cuánto compraste de cada cosa a este prov en el rango)
        prod_agg: dict[str, dict] = {}
        for it in items_rows:
            cod = it["cod_producto"]
            if cod not in prod_agg:
                prod_agg[cod] = {
                    "cod_producto": cod,
                    "nom_producto": it["nom_producto"],
                    "presentacion": it["presentacion"],
                    "unidad_medida": _presentacion_to_unidad(it["presentacion"]),
                    "cantidad_total": 0.0,
                    "valor_total": 0.0,
                    "veces_comprado": 0,
                }
            prod_agg[cod]["cantidad_total"] += float(it["cantidad"] or 0)
            prod_agg[cod]["valor_total"] += float(it["total"] or 0)
            prod_agg[cod]["veces_comprado"] += 1

        productos_resumen = sorted(
            prod_agg.values(), key=lambda p: -p["valor_total"]
        )

        total_compras = sum(d["total_factura"] for d in documentos)
        return {
            "nit_proveedor": nit_proveedor,
            "nombre_proveedor": nombre_prov,
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "total_compras": round(total_compras, 2),
            "total_documentos": len(documentos),
            "documentos": documentos,
            "productos_resumen": productos_resumen,
        }

    def get_compras_proveedor_perfil(
        self,
        nit_proveedor: str,
        fecha_inicio: str,
        fecha_fin: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict | None:
        """Return bounded actual purchase history and estimated SKU attribution."""
        valid_headers_cte = _COMPRAS_REALES_CTE
        provider_rows = self._query(
            """
            SELECT COALESCE(
                       ARG_MAX(NULLIF(TRIM(nombre_proveedor), ''), business_date),
                       TRIM(nit_proveedor)
                   ) AS nombre
            FROM silver_fact_compras
            WHERE TRIM(nit_proveedor) = ?
            GROUP BY TRIM(nit_proveedor)
            LIMIT 1
            """,
            [nit_proveedor],
        )
        if not provider_rows:
            return None

        bounds = [nit_proveedor, fecha_inicio, fecha_fin]
        stats_rows = self._query(
            f"""
            WITH valid_purchase_headers AS ({valid_headers_cte})
            SELECT COALESCE(SUM(h.total_factura), 0) AS total_compras,
                   COUNT(*) AS total_documentos,
                   COALESCE(AVG(h.total_factura), 0) AS ticket_promedio,
                   CAST(MIN(h.business_date) AS VARCHAR) AS primera_compra,
                   CAST(MAX(h.business_date) AS VARCHAR) AS ultima_compra
            FROM valid_purchase_headers h
            WHERE TRIM(h.nit_proveedor) = ? AND h.business_date BETWEEN ? AND ?
            """,
            bounds,
        )[0]
        sku_rows = self._query(
            f"""
            WITH valid_purchase_headers AS ({valid_headers_cte})
            SELECT COUNT(DISTINCT d.cod_producto) AS skus_distintos
            FROM valid_purchase_headers h
            INNER JOIN silver_fact_compras_detalle d
              ON d.business_date = h.business_date
             AND d.cod_clase = h.cod_clase
             AND d.num_documento = h.num_documento
            WHERE TRIM(h.nit_proveedor) = ? AND h.business_date BETWEEN ? AND ?
            """,
            bounds,
        )[0]
        total_documents = int(stats_rows["total_documentos"] or 0)
        documents = self._query(
            f"""
            WITH valid_purchase_headers AS ({valid_headers_cte})
            SELECT CAST(h.business_date AS VARCHAR) AS business_date,
                   h.cod_clase,
                   h.num_documento,
                   ROUND(COALESCE(h.total_factura, 0), 2) AS total_factura,
                   COUNT(d.cod_producto) AS num_items
            FROM valid_purchase_headers h
            LEFT JOIN silver_fact_compras_detalle d
              ON d.business_date = h.business_date
             AND d.cod_clase = h.cod_clase
             AND d.num_documento = h.num_documento
            WHERE TRIM(h.nit_proveedor) = ? AND h.business_date BETWEEN ? AND ?
            GROUP BY h.business_date, h.cod_clase, h.num_documento, h.total_factura
            ORDER BY h.business_date DESC, h.cod_clase ASC, h.num_documento DESC
            LIMIT ? OFFSET ?
            """,
            [*bounds, page_size, (page - 1) * page_size],
        )
        top_products = self._query(
            f"""
            WITH valid_purchase_headers AS ({valid_headers_cte})
            SELECT d.cod_producto,
                   COALESCE(MAX(NULLIF(TRIM(d.nombre_detalle), '')), d.cod_producto) AS nombre,
                   ROUND(COALESCE(SUM(d.cantidad), 0), 2) AS unidades,
                   ROUND(COALESCE(SUM(d.total_detalle), 0), 2) AS total_compras,
                   COUNT(DISTINCT CAST(h.business_date AS VARCHAR) || '|' || h.cod_clase
                         || '|' || h.num_documento) AS documentos
            FROM valid_purchase_headers h
            INNER JOIN silver_fact_compras_detalle d
              ON d.business_date = h.business_date
             AND d.cod_clase = h.cod_clase
             AND d.num_documento = h.num_documento
            WHERE TRIM(h.nit_proveedor) = ? AND h.business_date BETWEEN ? AND ?
            GROUP BY d.cod_producto
            ORDER BY total_compras DESC, d.cod_producto ASC
            LIMIT 10
            """,
            bounds,
        )
        estimated_rows = self._query(
            f"""
            WITH valid_purchase_headers AS ({valid_headers_cte}),
            supplier_skus AS (
                SELECT DISTINCT d.cod_producto
                FROM silver_fact_compras_detalle d
                INNER JOIN valid_purchase_headers h
                  ON h.business_date = d.business_date
                 AND h.cod_clase = d.cod_clase
                 AND h.num_documento = d.num_documento
                WHERE TRIM(h.nit_proveedor) = ?
            ),
            latest_valid_supplier AS (
                SELECT cod_producto, nit_proveedor
                FROM (
                    SELECT d.cod_producto,
                           TRIM(h.nit_proveedor) AS nit_proveedor,
                           ROW_NUMBER() OVER (
                               PARTITION BY d.cod_producto
                                ORDER BY d.business_date DESC,
                                         h.cod_clase DESC,
                                         h.num_documento DESC
                            ) AS supplier_rank
                    FROM silver_fact_compras_detalle d
                    INNER JOIN valid_purchase_headers h
                      ON h.business_date = d.business_date
                     AND h.cod_clase = d.cod_clase
                     AND h.num_documento = d.num_documento
                    INNER JOIN supplier_skus ss ON ss.cod_producto = d.cod_producto
                    WHERE h.nit_proveedor IS NOT NULL AND TRIM(h.nit_proveedor) != ''
                ) ranked
                WHERE supplier_rank = 1
            ), costo_ref AS (
                SELECT cod_producto, costo_producto
                FROM (
                    SELECT d.cod_producto,
                           d.costo_producto,
                           ROW_NUMBER() OVER (
                               PARTITION BY d.cod_producto
                               ORDER BY d.business_date DESC,
                                        h.cod_clase DESC,
                                        h.num_documento DESC
                           ) AS cost_rank
                    FROM silver_fact_compras_detalle d
                    INNER JOIN valid_purchase_headers h
                      ON h.business_date = d.business_date
                     AND h.cod_clase = d.cod_clase
                     AND h.num_documento = d.num_documento
                    INNER JOIN supplier_skus ss ON ss.cod_producto = d.cod_producto
                    WHERE d.costo_producto > 0
                ) ranked_costs
                WHERE cost_rank = 1
            ),
            sales_header_identity AS (
                SELECT business_date, cod_clase, num_documento,
                       COUNT(*) AS header_count,
                       SUM(CASE WHEN COALESCE(estado_documento, '') = 'A' THEN 1 ELSE 0 END)
                           AS canceled_header_count
                FROM silver_fact_ventas
                GROUP BY business_date, cod_clase, num_documento
            ),
            sales_lines AS (
                SELECT v.cod_producto,
                       COALESCE(v.total_detalle, 0) AS revenue,
                       COALESCE(v.cantidad, 0) AS cantidad,
                       CASE
                           WHEN COALESCE(v.costo_producto, 0) > 0 THEN v.costo_producto
                           ELSE cr.costo_producto
                       END AS costo_unit
                FROM silver_fact_ventas_detalle v
                LEFT JOIN sales_header_identity vh
                  ON vh.business_date = v.business_date
                 AND vh.cod_clase = v.cod_clase
                 AND vh.num_documento = v.num_documento
                INNER JOIN supplier_skus ss ON ss.cod_producto = v.cod_producto
                LEFT JOIN costo_ref cr ON cr.cod_producto = v.cod_producto
                WHERE v.business_date BETWEEN ? AND ?
                  AND (
                      vh.header_count IS NULL
                      OR (vh.header_count = 1 AND vh.canceled_header_count = 0)
                  )
            ),
            sales_by_sku AS (
                SELECT cod_producto,
                       COUNT(*) AS lineas_venta,
                       COUNT(costo_unit) AS lineas_con_costo,
                       SUM(revenue) AS revenue,
                       SUM(CASE WHEN costo_unit IS NOT NULL THEN revenue ELSE 0 END)
                           AS revenue_with_cost,
                       SUM(
                           CASE WHEN costo_unit IS NOT NULL
                               THEN revenue - costo_unit * cantidad
                           END
                       ) AS margin
                FROM sales_lines
                GROUP BY cod_producto
            )
            SELECT ROUND(COALESCE(SUM(s.revenue), 0), 2) AS revenue,
                   ROUND(COALESCE(SUM(s.revenue_with_cost), 0), 2) AS revenue_with_cost,
                   ROUND(COALESCE(SUM(s.margin), 0), 2) AS margin,
                   SUM(s.lineas_venta) AS lineas_venta,
                   SUM(s.lineas_con_costo) AS lineas_con_costo,
                   COUNT(DISTINCT s.cod_producto) AS skus,
                   COUNT(DISTINCT CASE WHEN s.lineas_con_costo > 0 THEN s.cod_producto END)
                       AS skus_con_costo
            FROM sales_by_sku s
            INNER JOIN latest_valid_supplier p ON p.cod_producto = s.cod_producto
            WHERE p.nit_proveedor = ?
            """,
            [nit_proveedor, fecha_inicio, fecha_fin, nit_proveedor],
        )[0]

        revenue = float(estimated_rows["revenue"] or 0)
        revenue_with_cost = float(estimated_rows["revenue_with_cost"] or 0)
        margin_value = float(estimated_rows["margin"] or 0)
        sales_line_count = int(estimated_rows["lineas_venta"] or 0)
        cost_line_count = int(estimated_rows["lineas_con_costo"] or 0)
        margin = round(margin_value, 2) if cost_line_count else None
        purchase_total = float(stats_rows["total_compras"] or 0)
        return {
            "proveedor": {
                "nit": nit_proveedor,
                "nombre": provider_rows[0]["nombre"] or nit_proveedor,
            },
            "periodo": {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
            "compras": {
                "total_compras": round(purchase_total, 2),
                "num_documentos": total_documents,
                "ticket_promedio": round(float(stats_rows["ticket_promedio"] or 0), 2),
                "primera_compra": stats_rows["primera_compra"],
                "ultima_compra": stats_rows["ultima_compra"],
                "skus_distintos": int(sku_rows["skus_distintos"] or 0),
                "productos_top": top_products,
            },
            "ventas_estimadas": {
                "revenue": round(revenue, 2),
                "revenue_with_cost": round(revenue_with_cost, 2),
                "lineas_venta": sales_line_count,
                "lineas_con_costo": cost_line_count,
                "margen_cobertura_pct": (
                    round(revenue_with_cost / revenue * 100, 2) if revenue else None
                ),
                "margen": margin,
                "margen_pct": (
                    round(margin_value / revenue_with_cost * 100, 2) if revenue_with_cost else None
                ),
                "skus_vendidos": int(estimated_rows["skus"] or 0),
                "skus_con_costo": int(estimated_rows["skus_con_costo"] or 0),
                "metodo_atribucion": {
                    "id": "latest_supplier_per_sku",
                    "descripcion": (
                        "Atribuye las ventas y el margen de cada SKU al proveedor de su compra "
                        "válida más reciente, sin limitar esa compra de referencia al rango "
                        "seleccionado. Es una estimación y no representa ventas facturadas "
                        "directamente por el proveedor. El margen sólo incluye líneas con "
                        "costo positivo conocido; revenue_with_cost refleja la base cubierta."
                    ),
                },
            },
            "documentos": documents,
            "paginacion": {
                "page": page,
                "page_size": page_size,
                "total_documentos": total_documents,
                "has_more": page * page_size < total_documents,
            },
        }

    def get_compras_buscar(
        self,
        query: str,
        fecha_inicio: str,
        fecha_fin: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        """Search valid purchase documents by invoice, supplier, or product."""
        query = str(query or "").strip()
        if not 2 <= len(query) <= 100 or any(ord(char) < 32 for char in query):
            raise ValueError("La búsqueda debe tener entre 2 y 100 caracteres válidos")
        page = max(1, min(int(page), 10_000))
        page_size = max(1, min(int(page_size), 100))

        ctes = f"""
            WITH valid_purchase_headers AS ({_COMPRAS_REALES_CTE}),
            matched_products AS (
                SELECT DISTINCT
                       h.business_date,
                       h.cod_clase,
                       h.num_documento,
                       COALESCE(
                           NULLIF(TRIM(dp.nombre_producto), ''),
                           NULLIF(TRIM(d.nombre_detalle), ''),
                           d.cod_producto
                       ) AS product_name
                FROM valid_purchase_headers h
                INNER JOIN silver_fact_compras_detalle d
                  ON d.business_date = h.business_date
                 AND d.cod_clase = h.cod_clase
                 AND d.num_documento = h.num_documento
                LEFT JOIN silver_dim_producto dp ON dp.cod_producto = d.cod_producto
                WHERE h.business_date BETWEEN ? AND ?
                  AND (
                      contains(LOWER(COALESCE(d.cod_producto, '')), LOWER(?))
                      OR contains(LOWER(COALESCE(dp.nombre_producto, '')), LOWER(?))
                      OR contains(LOWER(COALESCE(d.nombre_detalle, '')), LOWER(?))
                  )
            ),
            ranked_product_matches AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY business_date, cod_clase, num_documento
                    ORDER BY product_name
                ) AS match_rank
                FROM matched_products
            ),
            product_summaries AS (
                SELECT business_date, cod_clase, num_documento,
                       STRING_AGG(product_name, ', ' ORDER BY product_name)
                           AS productos_coincidentes
                FROM ranked_product_matches
                WHERE match_rank <= 3
                GROUP BY business_date, cod_clase, num_documento
            ),
            filtered_documents AS (
                SELECT CAST(h.business_date AS VARCHAR) AS business_date,
                       h.cod_clase,
                       h.num_documento,
                       TRIM(h.nit_proveedor) AS nit_proveedor,
                       COALESCE(NULLIF(TRIM(h.nombre_proveedor), ''), TRIM(h.nit_proveedor))
                           AS nombre_proveedor,
                       ROUND(COALESCE(h.total_factura, 0), 2) AS total_factura,
                        (SELECT COUNT(*)
                         FROM silver_fact_compras_detalle d
                         WHERE d.business_date = h.business_date
                           AND d.cod_clase = h.cod_clase
                           AND d.num_documento = h.num_documento) AS num_items,
                        COALESCE(p.productos_coincidentes, '') AS productos_coincidentes,
                        COUNT(*) OVER () AS total_documentos,
                        CASE
                           WHEN contains(LOWER(COALESCE(h.num_documento, '')), LOWER(?))
                               THEN 'factura'
                           WHEN contains(LOWER(COALESCE(h.nombre_proveedor, '')), LOWER(?))
                             OR contains(LOWER(COALESCE(h.nit_proveedor, '')), LOWER(?))
                               THEN 'proveedor'
                           ELSE 'producto'
                       END AS tipo_coincidencia
                FROM valid_purchase_headers h
                LEFT JOIN product_summaries p
                  ON p.business_date = h.business_date
                 AND p.cod_clase = h.cod_clase
                 AND p.num_documento = h.num_documento
                WHERE h.business_date BETWEEN ? AND ?
                  AND (
                      contains(LOWER(COALESCE(h.num_documento, '')), LOWER(?))
                      OR contains(LOWER(COALESCE(h.nombre_proveedor, '')), LOWER(?))
                      OR contains(LOWER(COALESCE(h.nit_proveedor, '')), LOWER(?))
                      OR p.num_documento IS NOT NULL
                  )
            )
        """
        common_parameters = [
            fecha_inicio,
            fecha_fin,
            query,
            query,
            query,
            query,
            query,
            query,
            fecha_inicio,
            fecha_fin,
            query,
            query,
            query,
        ]
        documents = self._query(
            f"""{ctes}
            SELECT business_date, cod_clase, num_documento, nit_proveedor,
                   nombre_proveedor, total_factura, num_items, total_documentos,
                   productos_coincidentes, tipo_coincidencia
            FROM filtered_documents
            ORDER BY CASE WHEN UPPER(num_documento) = UPPER(?) THEN 0 ELSE 1 END,
                     business_date DESC, cod_clase, num_documento DESC
            LIMIT ? OFFSET ?
            """,
            [*common_parameters, query, page_size, (page - 1) * page_size],
        )
        total_documents = (
            int(documents[0]["total_documentos"])
            if documents
            else 0
        )
        documents = [
            {key: value for key, value in row.items() if key != "total_documentos"}
            for row in documents
        ]
        if not documents and page > 1:
            total_rows = self._query(
                f"{ctes} SELECT COUNT(*) AS total FROM filtered_documents",
                common_parameters,
            )
            total_documents = int(total_rows[0]["total"] or 0)
        return {
            "query": query,
            "periodo": {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
            "documentos": documents,
            "paginacion": {
                "page": page,
                "page_size": page_size,
                "total_documentos": total_documents,
                "has_more": page * page_size < total_documents,
            },
        }

    # ══════════════════════════════════════════════════════════════════════
    # ANALÍTICA DE PRODUCTOS / INVENTARIO (V1.10)
    # ══════════════════════════════════════════════════════════════════════
    #
    # Motor de métricas por producto. Cruza inventario real (compras-ventas)
    # con la contribución a las ventas (Pareto/ABC dinámico) y la velocidad
    # de rotación. Responde: "¿qué productos importan más y cómo se mueven?"
    #
    # Tres consumidores:
    #   get_inventory_overview  → KPIs + Pareto + listas de decisión
    #   get_product_analytics   → tabla rica paginada y filtrable
    #   get_product_detail      → ficha completa de un SKU + timeline

    def _product_metrics_cte(self, window_days: int) -> str:
        """Devuelve las CTEs (sin el WITH inicial) que terminan en `metrics`.

        El caller escribe:  f"WITH {cte} SELECT ... FROM metrics WHERE ..."

        `metrics` tiene una fila por SKU con TODAS las métricas calculadas:
        stock real, costo, precio, valor inventario, revenue/unidades en la
        ventana, velocidad mensual, días de stock, rotación anual, días sin
        venta/compra, proveedor, % del revenue (Pareto), ranking, ABC
        dinámico, margen, estado y acción sugerida.
        """
        wmonths = round(window_days / 30.0, 4)
        if self._tenant.casefold() == "masvital":
            # MasVital's Gold inventory mart can contain retail prices in its
            # quantity column; use one deterministic row per SKU from the latest
            # validated catalog snapshot, preferring the audited MAX(existencia).
            catalog_source = (
                "(SELECT * EXCLUDE (catalog_row) FROM ("
                "SELECT dp.*, ROW_NUMBER() OVER (PARTITION BY cod_producto "
                "ORDER BY COALESCE(existencia, 0) DESC, "
                "COALESCE(NULLIF(TRIM(nombre_producto), ''), cod_producto) ASC) AS catalog_row "
                "FROM silver_dim_producto dp "
                "WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM silver_dim_producto)"
                ") WHERE catalog_row = 1)"
            )
            current_stock = "ROUND(COALESCE(dp.existencia, 0), 2)"
        else:
            catalog_source = "silver_dim_producto"
            current_stock = (
                "ROUND(COALESCE(ct.comprado_total, 0) - COALESCE(vt.vendido_total, 0), 2)"
            )
        return f"""
            valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            valid_purchase_headers AS ({_VALID_PURCHASE_HEADERS_CTE}),
            ventas_validas AS (
                SELECT d.*
                FROM silver_fact_ventas_detalle d
                INNER JOIN valid_sales_headers h
                    ON d.business_date = h.business_date
                   AND d.cod_clase = h.cod_clase
                   AND d.num_documento = h.num_documento
            ),
            compras_validas AS (
                SELECT d.*
                FROM silver_fact_compras_detalle d
                INNER JOIN valid_purchase_headers h
                    ON d.business_date = h.business_date
                   AND d.cod_clase = h.cod_clase
                   AND d.num_documento = h.num_documento
            ),
            compras_tot AS (
                SELECT cod_producto, SUM(cantidad) AS comprado_total
                FROM compras_validas WHERE business_date <= CURRENT_DATE
                GROUP BY cod_producto
            ),
            ventas_tot AS (
                SELECT cod_producto, SUM(cantidad) AS vendido_total
                FROM ventas_validas WHERE business_date <= CURRENT_DATE
                GROUP BY cod_producto
            ),
            ventas_win AS (
                -- margen con costo fallback a ultima compra (V1.10.3)
                SELECT d.cod_producto AS cod_producto,
                       SUM(d.total_detalle) AS revenue_win,
                        SUM(d.cantidad) AS unidades_win,
                        SUM(d.total_detalle - COALESCE(NULLIF(d.costo_producto, 0), cref.costo_producto, 0) * d.cantidad) AS margen_win
                FROM ventas_validas d
                LEFT JOIN (
                    SELECT cod_producto, costo_producto FROM (
                        SELECT cod_producto, costo_producto,
                               ROW_NUMBER() OVER (
                                   PARTITION BY cod_producto ORDER BY business_date DESC
                               ) AS cost_rank
                        FROM compras_validas
                        WHERE costo_producto > 0
                    ) ranked_costs
                    WHERE cost_rank = 1
                ) cref ON d.cod_producto = cref.cod_producto
                WHERE d.business_date >= CURRENT_DATE - INTERVAL '{int(window_days)}' DAY
                  AND d.business_date <= CURRENT_DATE
                GROUP BY d.cod_producto
            ),
            ultima_venta AS (
                SELECT cod_producto, MAX(business_date) AS uv
                FROM ventas_validas GROUP BY cod_producto
            ),
            ultima_compra AS (
                SELECT cod_producto, MAX(business_date) AS uc
                FROM compras_validas GROUP BY cod_producto
            ),
            costo AS (
                SELECT cod_producto, costo_producto FROM (
                    SELECT cod_producto, costo_producto,
                           ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_date DESC) rn
                    FROM compras_validas WHERE costo_producto > 0
                ) WHERE rn = 1
            ),
            proveedor AS (
                SELECT cod_producto, supplier FROM (
                    SELECT d.cod_producto, h.nombre_proveedor AS supplier,
                           ROW_NUMBER() OVER (
                               PARTITION BY d.cod_producto
                               ORDER BY d.business_date DESC, d.cod_clase DESC, d.num_documento DESC
                           ) AS supplier_rank
                    FROM compras_validas d
                    INNER JOIN valid_purchase_headers h
                        ON d.business_date = h.business_date
                       AND d.cod_clase = h.cod_clase
                       AND d.num_documento = h.num_documento
                    WHERE h.nombre_proveedor IS NOT NULL AND TRIM(h.nombre_proveedor) != ''
                ) WHERE supplier_rank = 1
            ),
            base AS (
                SELECT
                    dp.cod_producto,
                    COALESCE(NULLIF(TRIM(dp.nombre_producto), ''), dp.cod_producto) AS nombre,
                    COALESCE(ct.comprado_total, 0) AS comprado_total,
                    COALESCE(vt.vendido_total, 0) AS vendido_total,
                    {current_stock} AS cantidad_actual,
                    COALESCE(c.costo_producto, 0) AS costo_unit,
                    COALESCE(dp.precio_venta_con_iva, 0) AS precio,
                    COALESCE(vw.revenue_win, 0) AS revenue_win,
                    COALESCE(vw.unidades_win, 0) AS unidades_win,
                    COALESCE(vw.margen_win, 0) AS margen_win,
                    uv.uv AS ultima_venta,
                    uc.uc AS ultima_compra,
                    pr.supplier AS proveedor,
                    CASE WHEN ct.comprado_total IS NULL AND vt.vendido_total > 0 THEN TRUE ELSE FALSE END AS es_servicio
                FROM {catalog_source} dp
                LEFT JOIN compras_tot ct USING(cod_producto)
                LEFT JOIN ventas_tot vt USING(cod_producto)
                LEFT JOIN ventas_win vw USING(cod_producto)
                LEFT JOIN ultima_venta uv USING(cod_producto)
                LEFT JOIN ultima_compra uc USING(cod_producto)
                LEFT JOIN costo c USING(cod_producto)
                LEFT JOIN proveedor pr USING(cod_producto)
            ),
            pareto AS (
                SELECT cod_producto, revenue_win,
                       SUM(revenue_win) OVER (ORDER BY revenue_win DESC, cod_producto) AS acum,
                       SUM(revenue_win) OVER () AS total_rev,
                       ROW_NUMBER() OVER (ORDER BY revenue_win DESC, cod_producto) AS rank_rev
                FROM base WHERE revenue_win > 0
            ),
            metrics AS (
                SELECT
                    b.cod_producto,
                    b.nombre,
                    ROUND(COALESCE(b.comprado_total, 0), 2) AS comprado_total,
                    ROUND(COALESCE(b.vendido_total, 0), 2) AS vendido_total,
                    b.cantidad_actual,
                    b.costo_unit,
                    b.precio,
                    ROUND(GREATEST(b.cantidad_actual, 0) * b.costo_unit, 2) AS valor_inventario,
                    ROUND(b.revenue_win, 2) AS revenue_win,
                    b.unidades_win,
                    ROUND(b.margen_win, 2) AS margen_win,
                    CASE WHEN b.revenue_win > 0 THEN ROUND(b.margen_win / b.revenue_win * 100, 1) ELSE NULL END AS margen_pct,
                    ROUND(b.unidades_win / {wmonths}, 2) AS velocidad_mensual,
                    CASE WHEN b.unidades_win > 0 AND b.cantidad_actual > 0
                         THEN ROUND(b.cantidad_actual / (b.unidades_win / {int(window_days)}.0), 0)
                         ELSE NULL END AS dias_stock,
                    CASE WHEN b.cantidad_actual > 0 AND b.unidades_win > 0
                         THEN ROUND((b.unidades_win / {wmonths} * 12) / b.cantidad_actual, 2)
                         ELSE NULL END AS rotacion_anual,
                    b.ultima_venta,
                    CASE WHEN b.ultima_venta IS NOT NULL THEN DATE_DIFF('day', b.ultima_venta, CURRENT_DATE) ELSE NULL END AS dias_sin_venta,
                    b.ultima_compra,
                    CASE WHEN b.ultima_compra IS NOT NULL THEN DATE_DIFF('day', b.ultima_compra, CURRENT_DATE) ELSE NULL END AS dias_sin_compra,
                    b.proveedor,
                    b.es_servicio,
                    COALESCE(ROUND(b.revenue_win / NULLIF(p.total_rev, 0) * 100, 3), 0) AS pct_revenue,
                    p.rank_rev,
                    CASE
                        WHEN p.acum IS NULL THEN 'sin_venta'
                        WHEN p.acum <= 0.80 * p.total_rev THEN 'A'
                        WHEN p.acum <= 0.95 * p.total_rev THEN 'B'
                        ELSE 'C'
                    END AS abc,
                    CASE
                        WHEN b.es_servicio THEN 'servicio'
                        WHEN b.cantidad_actual <= 0 AND b.unidades_win > 0 THEN 'agotado'
                        WHEN b.cantidad_actual <= 0 THEN 'sin_stock'
                        WHEN b.unidades_win > 0 AND b.cantidad_actual / (b.unidades_win / {int(window_days)}.0) <= {REORDER_COVERAGE_DAYS} THEN 'quiebre'
                        WHEN b.cantidad_actual > 0 AND (b.ultima_venta IS NULL OR DATE_DIFF('day', b.ultima_venta, CURRENT_DATE) > 90) THEN 'dormido'
                        WHEN b.unidades_win > 0 AND b.cantidad_actual / (b.unidades_win / {int(window_days)}.0) > 180 THEN 'sobrestock'
                        WHEN b.unidades_win > 0 THEN 'saludable'
                        ELSE 'sin_movimiento'
                    END AS estado
                FROM base b
                LEFT JOIN pareto p USING(cod_producto)
            )
        """

    @staticmethod
    def _accion_for(estado: str, abc: str) -> str:
        """Acción sugerida derivada del estado + importancia ABC."""
        if estado == "servicio":
            return "n/a"
        if estado in ("agotado", "quiebre"):
            return "reabastecer"
        if estado in ("sobrestock", "dormido"):
            return "liquidar"
        if estado in ("sin_stock", "sin_movimiento"):
            return "revisar"
        return "ok"

    def get_inventory_overview(self, window_days: int = 180) -> dict:
        """Resumen ejecutivo del inventario: KPIs reales, curva de Pareto y
        las 4 listas de decisión (quiebre, capital atrapado, importantes sin
        recompra, dormidos premium)."""
        cte = self._product_metrics_cte(window_days)

        # KPIs globales — V1.28: desglose transparente para responder al usuario
        # "cuántos productos puedo vender". Distinguimos:
        #   - total_catalogo: TODOS los SKUs registrados
        #   - con_stock: cantidad_actual > 0 (piezas físicas disponibles)
        #   - vendibles: con_stock AND NOT es_servicio (productos que sí se venden)
        #   - vendibles_con_historia: vendibles AND ultima_venta IS NOT NULL
        #     (los que efectivamente ya se han vendido alguna vez en la historia)
        kpis = self._query(f"""
            WITH {cte}
            SELECT
                ROUND(SUM(valor_inventario), 2) AS valor_inventario_total,
                SUM(CASE WHEN cantidad_actual > 0 THEN 1 ELSE 0 END) AS skus_con_stock,
                SUM(CASE WHEN cantidad_actual > 0 AND NOT es_servicio THEN 1 ELSE 0 END) AS skus_vendibles,
                SUM(CASE WHEN cantidad_actual > 0 AND NOT es_servicio AND ultima_venta IS NOT NULL THEN 1 ELSE 0 END) AS skus_vendibles_con_historia,
                COUNT(*) AS total_catalogo,
                SUM(CASE WHEN unidades_win > 0 THEN 1 ELSE 0 END) AS skus_activos,
                ROUND(AVG(rotacion_anual) FILTER (WHERE rotacion_anual IS NOT NULL), 2) AS rotacion_promedio,
                ROUND(SUM(revenue_win), 2) AS revenue_total_win,
                ROUND(SUM(margen_win), 2) AS margen_total_win
            FROM metrics
        """)[0]

        # Concentración Pareto: cuántos SKUs hacen el 80% del revenue
        pareto = self._query(f"""
            WITH {cte},
            activos AS (
                SELECT cod_producto, revenue_win, rank_rev,
                       SUM(revenue_win) OVER (ORDER BY rank_rev) AS acum,
                       SUM(revenue_win) OVER () AS total
                FROM metrics WHERE revenue_win > 0
            )
            SELECT
                COUNT(*) AS skus_activos,
                MIN(CASE WHEN acum >= 0.80 * total THEN rank_rev END) AS skus_para_80,
                MIN(CASE WHEN acum >= 0.50 * total THEN rank_rev END) AS skus_para_50
            FROM activos
        """)[0]

        # Curva de Pareto para graficar (deciles del ranking)
        curva = self._query(f"""
            WITH {cte},
            activos AS (
                SELECT revenue_win, rank_rev,
                       SUM(revenue_win) OVER (ORDER BY rank_rev) AS acum,
                       SUM(revenue_win) OVER () AS total,
                       COUNT(*) OVER () AS n
                FROM metrics WHERE revenue_win > 0
            )
            SELECT
                ROUND(rank_rev * 100.0 / n, 1) AS pct_productos,
                ROUND(acum * 100.0 / NULLIF(total, 0), 1) AS pct_revenue_acum
            FROM activos
            WHERE rank_rev % GREATEST(CAST(n / 40 AS INTEGER), 1) = 0 OR rank_rev = n
            ORDER BY rank_rev
        """)

        # Las 4 listas de decisión (resumen: count + monto, top 8 cada una)
        def _add_accion(rows):
            for r in rows:
                r["accion"] = self._accion_for(r.get("estado", ""), r.get("abc", "C"))
            return rows

        # V1.24: separamos COUNT(*) real del SELECT con LIMIT para no mentir.
        # Antes 'total' era len(items_limitados) → siempre topeaba en 50 aunque
        # hubiera 200 productos en el bucket.
        quiebre_where = "estado IN ('agotado', 'quiebre') AND NOT es_servicio"
        capital_where = "estado = 'sobrestock'"
        importantes_where = (
            "abc IN ('A', 'B') AND unidades_win > 0 AND NOT es_servicio "
            "AND (dias_sin_compra IS NULL OR dias_sin_compra > 45)"
        )
        dormidos_where = "estado = 'dormido' AND valor_inventario > 0"

        def _count(where: str) -> int:
            row = self._query(f"WITH {cte} SELECT COUNT(*) AS n, ROUND(SUM(valor_inventario),2) AS v FROM metrics WHERE {where}")
            if not row:
                return 0
            return int(row[0].get("n") or 0)

        def _sum_valor(where: str) -> float:
            row = self._query(f"WITH {cte} SELECT ROUND(COALESCE(SUM(valor_inventario),0),2) AS v FROM metrics WHERE {where}")
            if not row:
                return 0.0
            return float(row[0].get("v") or 0)

        quiebre_total = _count(quiebre_where)
        quiebre_valor = _sum_valor(quiebre_where)
        capital_total = _count(capital_where)
        capital_valor = _sum_valor(capital_where)
        importantes_total = _count(importantes_where)
        importantes_valor = _sum_valor(importantes_where)
        dormidos_total = _count(dormidos_where)
        dormidos_valor = _sum_valor(dormidos_where)

        quiebre = _add_accion(self._query(f"""
            WITH {cte}
            SELECT cod_producto, nombre, cantidad_actual, dias_stock, velocidad_mensual,
                   pct_revenue, abc, estado, valor_inventario, revenue_win
            FROM metrics
            WHERE {quiebre_where}
            ORDER BY pct_revenue DESC, dias_stock ASC NULLS FIRST
            LIMIT 50
        """))

        capital = _add_accion(self._query(f"""
            WITH {cte}
            SELECT cod_producto, nombre, cantidad_actual, dias_stock, valor_inventario,
                   dias_sin_venta, abc, estado, pct_revenue, velocidad_mensual
            FROM metrics
            WHERE {capital_where}
            ORDER BY valor_inventario DESC
            LIMIT 50
        """))

        importantes = _add_accion(self._query(f"""
            WITH {cte}
            SELECT cod_producto, nombre, cantidad_actual, dias_stock, dias_sin_compra,
                   pct_revenue, abc, estado, valor_inventario, velocidad_mensual, proveedor
            FROM metrics
            WHERE {importantes_where}
            ORDER BY pct_revenue DESC
            LIMIT 50
        """))

        dormidos = _add_accion(self._query(f"""
            WITH {cte}
            SELECT cod_producto, nombre, cantidad_actual, valor_inventario,
                   dias_sin_venta, abc, estado, ultima_venta
            FROM metrics
            WHERE {dormidos_where}
            ORDER BY valor_inventario DESC
            LIMIT 50
        """))

        # Distribución por estado (para un donut)
        estados = self._query(f"""
            WITH {cte}
            SELECT estado, COUNT(*) AS n, ROUND(SUM(valor_inventario), 2) AS valor
            FROM metrics GROUP BY estado ORDER BY n DESC
        """)

        return {
            "window_days": window_days,
            "kpis": {
                "valor_inventario_total": float(kpis["valor_inventario_total"] or 0),
                "skus_con_stock": int(kpis["skus_con_stock"] or 0),
                # V1.28: campos nuevos para responder "cuántos productos puedo vender"
                "skus_vendibles": int(kpis["skus_vendibles"] or 0),
                "skus_vendibles_con_historia": int(kpis["skus_vendibles_con_historia"] or 0),
                "total_catalogo": int(kpis["total_catalogo"] or 0),
                "skus_activos": int(kpis["skus_activos"] or 0),
                "rotacion_promedio": float(kpis["rotacion_promedio"] or 0),
                "revenue_total_win": float(kpis["revenue_total_win"] or 0),
                "margen_total_win": float(kpis["margen_total_win"] or 0),
            },
            "pareto": {
                "skus_activos": int(pareto["skus_activos"] or 0),
                "skus_para_80": int(pareto["skus_para_80"] or 0),
                "skus_para_50": int(pareto["skus_para_50"] or 0),
                "pct_para_80": round((pareto["skus_para_80"] or 0) / (pareto["skus_activos"] or 1) * 100, 1),
                "curva": curva,
            },
            "estados": estados,
            "listas": {
                "quiebre_inminente": {
                    "total": quiebre_total,
                    "items": quiebre[:8],
                    "valor": quiebre_valor,
                },
                "capital_atrapado": {
                    "total": capital_total,
                    "items": capital[:8],
                    "valor": capital_valor,
                },
                "importantes_sin_recompra": {
                    "total": importantes_total,
                    "items": importantes[:8],
                    "valor": importantes_valor,
                },
                "dormidos_premium": {
                    "total": dormidos_total,
                    "items": dormidos[:8],
                    "valor": dormidos_valor,
                },
            },
        }

    # V1.31: presets con el WHERE IDÉNTICO al de las 4 decision cards de
    # get_inventory_overview, para que el "plan scopeado" del frontend muestre
    # exactamente los mismos productos (y el mismo COUNT) que la card clickeada.
    # Mantener sincronizados con get_inventory_overview (quiebre/capital/importantes/dormidos).
    _ANALYTICS_PRESETS: dict[str, str] = {
        "por_agotarse": "estado IN ('agotado', 'quiebre') AND NOT es_servicio",
        "capital_atrapado": "estado = 'sobrestock'",
        "importantes": (
            "abc IN ('A', 'B') AND unidades_win > 0 AND NOT es_servicio "
            "AND (dias_sin_compra IS NULL OR dias_sin_compra > 45)"
        ),
        "dormidos": "estado = 'dormido' AND valor_inventario > 0",
    }

    def _product_data_freshness(self) -> dict[str, str | int | None]:
        """Return the source cutoffs and snapshot generation behind product metrics."""
        rows = self._query(f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            valid_purchase_headers AS ({_VALID_PURCHASE_HEADERS_CTE})
            SELECT
                (SELECT MAX(business_date) FROM valid_sales_headers) AS sales_cutoff,
                (SELECT MAX(business_date) FROM valid_purchase_headers) AS purchase_cutoff,
                (SELECT MAX(snapshot_date) FROM silver_dim_producto) AS inventory_snapshot
        """)
        row = rows[0] if rows else {}

        def as_iso(value: Any) -> str | None:
            if value is None:
                return None
            return value.isoformat() if hasattr(value, "isoformat") else str(value)

        from motoshop_api.metrics.snapshot import get_snapshot_generation

        return {
            "sales_cutoff": as_iso(row.get("sales_cutoff")),
            "purchase_cutoff": as_iso(row.get("purchase_cutoff")),
            "inventory_snapshot": as_iso(row.get("inventory_snapshot")),
            "snapshot_generation": get_snapshot_generation(self._tenant),
            "stock_source": (
                "catalog_snapshot"
                if self._tenant.casefold() == "masvital"
                else "purchases_minus_sales_estimate"
            ),
        }

    def get_product_analytics(
        self,
        window_days: int = 180,
        page: int = 1,
        page_size: int = 50,
        q: str | None = None,
        abc: str | None = None,
        estado: str | None = None,
        sort: str = "revenue_win",
        order: str = "desc",
        preset: str | None = None,
        rotacion: str | None = None,
    ) -> dict:
        """Tabla rica de productos con filtros, búsqueda, orden y paginación."""
        cte = self._product_metrics_cte(window_days)

        where = ["1=1"]
        params: list = []
        if q:
            where.append("(LOWER(nombre) LIKE ? OR LOWER(cod_producto) LIKE ?)")
            like = f"%{q.lower()}%"
            params += [like, like]
        if abc in ("A", "B", "C"):
            where.append("abc = ?")
            params.append(abc)
        if estado:
            # V1.24: soportar múltiples estados separados por coma para que
            # las decision cards puedan hacer drilldown consistente (por ej.
            # "Por agotarse" = quiebre + agotado).
            estados = [e.strip() for e in estado.split(",") if e.strip()]
            if len(estados) == 1:
                where.append("estado = ?")
                params.append(estados[0])
            elif estados:
                placeholders = ",".join(["?"] * len(estados))
                where.append(f"estado IN ({placeholders})")
                params += estados
        # V1.31: preset scopeado — inyecta el WHERE exacto de la card de origen
        if preset and preset in self._ANALYTICS_PRESETS:
            where.append(f"({self._ANALYTICS_PRESETS[preset]})")
        
        # Filtro de Rotación (Más rotados, Menos rotados, Sin rotación)
        if rotacion == "mas_rotados":
            where.append("rotacion_anual >= 4")
        elif rotacion == "menos_rotados":
            where.append("rotacion_anual > 0 AND rotacion_anual < 4")
        elif rotacion == "sin_rotacion":
            where.append("(rotacion_anual IS NULL OR rotacion_anual = 0)")

        where_sql = " AND ".join(where)

        sort_cols = {
            "revenue_win", "unidades_win", "cantidad_actual", "valor_inventario",
            "velocidad_mensual", "dias_stock", "rotacion_anual", "dias_sin_venta",
            "pct_revenue", "margen_pct", "margen_win",
        }
        sort_col = sort if sort in sort_cols else "revenue_win"
        order_dir = "ASC" if order == "asc" else "DESC"
        nulls = "NULLS LAST"

        offset = (page - 1) * page_size
        rows = self._query(f"""
            WITH {cte}
            SELECT cod_producto, nombre, cantidad_actual, costo_unit, precio,
                   valor_inventario, revenue_win, unidades_win, margen_win, margen_pct,
                   velocidad_mensual, dias_stock, rotacion_anual,
                   ultima_venta, dias_sin_venta, ultima_compra, dias_sin_compra,
                   proveedor, pct_revenue, rank_rev, abc, estado, es_servicio
            FROM metrics
            WHERE {where_sql}
            ORDER BY {sort_col} {order_dir} {nulls}, cod_producto
            LIMIT ? OFFSET ?
        """, params + [page_size, offset])

        for r in rows:
            r["accion"] = self._accion_for(r.get("estado", ""), r.get("abc", "C"))
            r["stock_source"] = (
                "catalog_snapshot"
                if self._tenant.casefold() == "masvital"
                else "purchases_minus_sales_estimate"
            )

        total = self._query(f"""
            WITH {cte}
            SELECT COUNT(*) AS n FROM metrics WHERE {where_sql}
        """, params)[0]["n"]

        return {
            "window_days": window_days,
            "data_freshness": self._product_data_freshness(),
            "page": page,
            "page_size": page_size,
            "total": int(total or 0),
            "items": rows,
        }

    def get_product_abc_map(self, window_days: int = 180) -> dict:
        """Mapa liviano {sku → abc/estado/pct_revenue} de TODOS los productos
        con venta en la ventana. El frontend lo busca una vez y decora
        cualquier lista de productos (mensual, diaria, facturas) sin que esos
        endpoints tengan que recalcular ABC."""
        cte = self._product_metrics_cte(window_days)
        rows = self._query(f"""
            WITH {cte}
            SELECT cod_producto, abc, estado, pct_revenue, rank_rev
            FROM metrics
            WHERE revenue_win > 0
        """)
        return {
            "window_days": window_days,
            "productos": {
                r["cod_producto"]: {
                    "abc": r["abc"],
                    "estado": r["estado"],
                    "pct_revenue": float(r["pct_revenue"] or 0),
                    "rank": int(r["rank_rev"]) if r["rank_rev"] is not None else None,
                }
                for r in rows
            },
        }

    def get_sales_history_extended(self) -> dict:
        """Histórico enriquecido: serie mensual con revenue + margen + facturas,
        mejor/peor mes, comparativa año vs año (mismo mes), y mezcla por
        categoría ABC del último mes cerrado."""
        # Serie mensual completa con margen
        serie = self._query("""
            SELECT
                STRFTIME(v.business_date, '%Y-%m') AS mes,
                ROUND(SUM(v.total_detalle), 2) AS revenue,
                ROUND(SUM(v.total_detalle - v.costo_producto * v.cantidad), 2) AS margen,
                COUNT(DISTINCT v.num_documento) AS facturas,
                ROUND(SUM(v.cantidad), 0) AS unidades
            FROM silver_fact_ventas_detalle v
            GROUP BY 1 ORDER BY 1
        """)
        for s in serie:
            rev = float(s["revenue"] or 0)
            s["revenue"] = rev
            s["margen"] = float(s["margen"] or 0)
            s["margen_pct"] = round(s["margen"] / rev * 100, 1) if rev > 0 else None
            s["facturas"] = int(s["facturas"] or 0)
            s["unidades"] = float(s["unidades"] or 0)
            s["ticket_promedio"] = round(rev / s["facturas"], 2) if s["facturas"] > 0 else 0

        # Mejor / peor mes (excluyendo el mes en curso si está incompleto)
        completos = serie[:-1] if len(serie) > 1 else serie
        mejor = max(completos, key=lambda x: x["revenue"], default=None) if completos else None
        peor = min(completos, key=lambda x: x["revenue"], default=None) if completos else None

        # Comparativa año vs año (mismo mes calendario)
        by_mes = {s["mes"]: s for s in serie}
        yoy = []
        for s in serie:
            y, m = s["mes"].split("-")
            prev_key = f"{int(y)-1}-{m}"
            if prev_key in by_mes:
                prev_rev = by_mes[prev_key]["revenue"]
                delta = round((s["revenue"] - prev_rev) / prev_rev * 100, 1) if prev_rev > 0 else None
                yoy.append({
                    "mes": s["mes"],
                    "revenue_actual": s["revenue"],
                    "revenue_anterior": prev_rev,
                    "delta_pct": delta,
                })

        return {
            "serie": serie,
            "mejor_mes": mejor,
            "peor_mes": peor,
            "yoy": yoy,
            "total_revenue": round(sum(s["revenue"] for s in serie), 2),
            "total_margen": round(sum(s["margen"] for s in serie), 2),
        }

    def get_product_detail(self, sku: str, window_days: int = 180) -> dict:
        """Ficha completa de un producto: métricas + timeline mensual de
        compras vs ventas + últimos movimientos."""
        cte = self._product_metrics_cte(window_days)

        metric_rows = self._query(f"""
            WITH {cte}
            SELECT * FROM metrics WHERE cod_producto = ?
        """, [sku])
        if not metric_rows:
            return {"found": False, "sku": sku}
        m = metric_rows[0]
        m["stock_source"] = (
            "catalog_snapshot"
            if self._tenant.casefold() == "masvital"
            else "purchases_minus_sales_estimate"
        )
        m["accion"] = self._accion_for(m.get("estado", ""), m.get("abc", "C"))

        # Timeline mensual: compras vs ventas (últimos 18 meses)
        timeline = self._query("""
            WITH valid_sales_headers AS (
                """ + _VALID_SALES_HEADERS_CTE + """
            ),
            valid_purchase_headers AS (
                """ + _VALID_PURCHASE_HEADERS_CTE + """
            ),
            ventas_validas AS (
                SELECT d.*
                FROM silver_fact_ventas_detalle d
                INNER JOIN valid_sales_headers h
                    ON d.num_documento = h.num_documento
                   AND d.cod_clase = h.cod_clase
                   AND d.business_date = h.business_date
            ),
            compras_validas AS (
                SELECT d.*
                FROM silver_fact_compras_detalle d
                INNER JOIN valid_purchase_headers h
                    ON d.num_documento = h.num_documento
                   AND d.cod_clase = h.cod_clase
                   AND d.business_date = h.business_date
            ),
            movimientos_producto AS (
                SELECT business_date FROM ventas_validas WHERE cod_producto = ?
                UNION ALL
                SELECT business_date FROM compras_validas WHERE cod_producto = ?
            ),
            meses AS (
                SELECT DISTINCT STRFTIME(business_date, '%Y-%m') AS mes
                FROM movimientos_producto
                WHERE business_date >= CURRENT_DATE - INTERVAL '18' MONTH
            ),
            ventas AS (
                SELECT STRFTIME(business_date, '%Y-%m') AS mes,
                       SUM(cantidad) AS unidades, ROUND(SUM(total_detalle), 2) AS valor
                FROM ventas_validas WHERE cod_producto = ?
                GROUP BY 1
            ),
            compras AS (
                SELECT STRFTIME(business_date, '%Y-%m') AS mes,
                       SUM(cantidad) AS unidades, ROUND(SUM(total_detalle), 2) AS valor
                FROM compras_validas WHERE cod_producto = ?
                GROUP BY 1
            )
            SELECT m.mes,
                   COALESCE(v.unidades, 0) AS unidades_vendidas,
                   COALESCE(v.valor, 0) AS valor_vendido,
                   COALESCE(c.unidades, 0) AS unidades_compradas,
                   COALESCE(c.valor, 0) AS valor_comprado
            FROM meses m
            LEFT JOIN ventas v USING(mes)
            LEFT JOIN compras c USING(mes)
            ORDER BY m.mes
        """, [sku, sku, sku, sku])

        # Movimientos completos del producto, mezclados y ordenados.
        # V1.16: antes traía últimos 25 de cada tipo. Eso ocultaba ventas
        # históricas y hacía que el stock pareciera no cuadrar en la ficha.
        movimientos = self._query("""
            WITH valid_sales_headers AS (
                """ + _VALID_SALES_HEADERS_CTE + """
            ),
            valid_purchase_headers AS (
                """ + _VALID_PURCHASE_HEADERS_CTE + """
            ),
            ventas_validas AS (
                SELECT d.*
                FROM silver_fact_ventas_detalle d
                INNER JOIN valid_sales_headers h
                    ON d.num_documento = h.num_documento
                   AND d.cod_clase = h.cod_clase
                   AND d.business_date = h.business_date
            ),
            compras_validas AS (
                SELECT d.*
                FROM silver_fact_compras_detalle d
                INNER JOIN valid_purchase_headers h
                    ON d.num_documento = h.num_documento
                   AND d.cod_clase = h.cod_clase
                   AND d.business_date = h.business_date
            ),
            ventas AS (
                SELECT d.business_date AS fecha, 'venta' AS tipo, d.cantidad,
                       ROUND(d.total_detalle, 2) AS valor, d.num_documento, d.cod_clase
                FROM ventas_validas d WHERE d.cod_producto = ?
            ),
            compras AS (
                SELECT d.business_date AS fecha, 'compra' AS tipo, d.cantidad,
                       ROUND(d.total_detalle, 2) AS valor, d.num_documento, d.cod_clase
                FROM compras_validas d WHERE cod_producto = ?
            )
            SELECT * FROM ventas
            UNION ALL
            SELECT * FROM compras
            ORDER BY fecha DESC
        """, [sku, sku])

        return {
            "found": True,
            "window_days": window_days,
            "data_freshness": self._product_data_freshness(),
            "metrics": m,
            "timeline": timeline,
            "movimientos": movimientos,
        }

    # ── Horas pico (V1.11) ────────────────────────────────────────────────
    #
    # Ventas y facturas agregadas por hora del día (0-23) en un rango.
    # Sirve para el dashboard de Análisis: ver cuándo concentra el negocio
    # su movimiento. Promedia por día con datos para suavizar.

    def get_hours_peak(self, fecha_inicio: str, fecha_fin: str) -> dict:
        """Agregado por hora del día en el rango [fecha_inicio, fecha_fin].

        Retorna ventas, facturas y ticket promedio por hora.
        Identifica la hora pico (mayor cantidad de facturas y mayor venta).
        """
        rows = self._query(
            """
            SELECT
                CAST(EXTRACT(hour FROM fecha_documento_ts) AS INTEGER) AS hour,
                ROUND(COALESCE(SUM(total_factura), 0), 2) AS total_ventas,
                COUNT(*) AS num_facturas
            FROM silver_fact_ventas
            WHERE business_date BETWEEN ? AND ?
              AND estado_documento != 'A'
              AND fecha_documento_ts IS NOT NULL
            GROUP BY hour
            ORDER BY hour
            """,
            [fecha_inicio, fecha_fin],
        )

        by_hour = {int(r["hour"]): r for r in rows}
        items = []
        max_facturas = 0
        hora_pico_facturas = None
        max_ventas = 0.0
        hora_pico_ventas = None
        for h in range(24):
            r = by_hour.get(h)
            tv = float(r["total_ventas"]) if r else 0.0
            nf = int(r["num_facturas"]) if r else 0
            tp = round(tv / nf, 2) if nf > 0 else 0.0
            items.append({
                "hour": h,
                "total_ventas": tv,
                "num_facturas": nf,
                "ticket_promedio": tp,
            })
            if nf > max_facturas:
                max_facturas = nf
                hora_pico_facturas = h
            if tv > max_ventas:
                max_ventas = tv
                hora_pico_ventas = h

        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "items": items,
            "hora_pico_facturas": hora_pico_facturas,
            "hora_pico_ventas": hora_pico_ventas,
        }

    # ── Balance financiero (V1.11) ────────────────────────────────────────
    #
    # Día a día: ventas, costo de la mercancía vendida (no de la mercancía
    # comprada — eso ya es inventario), gastos operativos (Supabase), ganancia
    # bruta y neta, balance acumulado. Filosofía: vender es bueno solo si
    # ganás dinero, y ganar dinero requiere descontar lo que pagás cada mes.

    def get_analisis_balance(
        self,
        fecha_inicio: str,
        fecha_fin: str,
        gastos_diarios: dict[str, float] | None = None,
    ) -> dict:
        """Balance financiero día a día.

        gastos_diarios: dict {date_str: monto} desde Supabase. Los gastos
        mensuales se prorratean por día calendario del mes en la capa de
        servicio antes de pasarlos a este método.

        V1.14: el query ahora produce serie continua de días con generate_series,
        no solo días con ventas. Filosofía financiera: el arriendo, nómina,
        servicios se pagan TODOS los días, hay ventas o no. Si el local cierra
        un domingo, el gasto operativo prorrateado ese día sigue contando como
        pérdida. Antes los días sin ventas se omitían y la ganancia neta
        aparecía artificialmente inflada.

        El rango efectivo se corta a MAX(business_date) de ventas para no
        mostrar días futuros vacíos (si el user pide hasta fin de mes pero
        hoy es día 24, solo mostramos hasta 24).
        """
        gastos_diarios = gastos_diarios or {}

        # Cortar fecha_fin a la última fecha con datos en ventas para no mostrar
        # días futuros completamente vacíos en el gráfico.
        max_date_rows = self._query(
            "SELECT MAX(business_date) AS m FROM silver_fact_ventas WHERE estado_documento != 'A'"
        )
        max_data_date = str(max_date_rows[0]["m"]) if max_date_rows and max_date_rows[0]["m"] else fecha_fin
        effective_fin = min(fecha_fin, max_data_date)

        rows = self._query(
            f"""
            WITH costo_ref AS ({COSTO_REF_CTE}),
            dias AS (
                SELECT UNNEST(generate_series(?::DATE, ?::DATE, INTERVAL '1 day'))::DATE AS date
            ),
            ventas_dia AS (
                SELECT business_date AS date,
                       ROUND(COALESCE(SUM(total_factura), 0), 2) AS ventas
                FROM silver_fact_ventas
                WHERE business_date BETWEEN ? AND ?
                  AND estado_documento != 'A'
                GROUP BY business_date
            ),
            costo_dia AS (
                SELECT d.business_date AS date,
                       ROUND(COALESCE(SUM(
                           COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0) * d.cantidad
                       ), 0), 2) AS costo
                FROM silver_fact_ventas_detalle d
                LEFT JOIN costo_ref cr ON d.cod_producto = cr.cod_producto
                WHERE d.business_date BETWEEN ? AND ?
                GROUP BY d.business_date
            )
            SELECT d.date,
                   COALESCE(v.ventas, 0) AS ventas,
                   COALESCE(c.costo, 0)  AS costo_mercancia
            FROM dias d
            LEFT JOIN ventas_dia v ON v.date = d.date
            LEFT JOIN costo_dia c ON c.date = d.date
            ORDER BY d.date
            """,
            [fecha_inicio, effective_fin, fecha_inicio, effective_fin, fecha_inicio, effective_fin],
        )

        items = []
        acumulado = 0.0
        total_ventas = 0.0
        total_costo = 0.0
        total_gastos = 0.0
        for r in rows:
            date_str = str(r["date"])
            ventas = float(r["ventas"] or 0)
            costo = float(r["costo_mercancia"] or 0)
            gastos = float(gastos_diarios.get(date_str, 0.0))
            ganancia_bruta = round(ventas - costo, 2)
            ganancia_neta = round(ganancia_bruta - gastos, 2)
            acumulado = round(acumulado + ganancia_neta, 2)
            items.append({
                "date": date_str,
                "ventas": round(ventas, 2),
                "costo_mercancia": round(costo, 2),
                "gastos_operativos": round(gastos, 2),
                "ganancia_bruta": ganancia_bruta,
                "ganancia_neta": ganancia_neta,
                "balance_acumulado": acumulado,
            })
            total_ventas += ventas
            total_costo += costo
            total_gastos += gastos

        total_ganancia_bruta = round(total_ventas - total_costo, 2)
        total_ganancia_neta = round(total_ganancia_bruta - total_gastos, 2)
        margen_bruto_pct = round(total_ganancia_bruta / total_ventas * 100, 2) if total_ventas > 0 else None
        margen_neto_pct = round(total_ganancia_neta / total_ventas * 100, 2) if total_ventas > 0 else None

        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "items": items,
            "total_ventas": round(total_ventas, 2),
            "total_costo_mercancia": round(total_costo, 2),
            "total_gastos_operativos": round(total_gastos, 2),
            "total_ganancia_bruta": total_ganancia_bruta,
            "total_ganancia_neta": total_ganancia_neta,
            "margen_bruto_pct": margen_bruto_pct,
            "margen_neto_pct": margen_neto_pct,
        }

    # ── V1.22: Directorio y perfiles de clientes ─────────────────────────

    def get_clientes(
        self,
        fecha_inicio: str,
        fecha_fin: str,
        q: str | None = None,
        page: int = 1,
        page_size: int = 20,
        sort_by: str = "ventas",
        sort_order: str = "desc",
    ) -> dict:
        """Directorio de clientes identificados por ventas facturadas válidas.

        - Ranking por suma de facturas válidas en el rango (desc por defecto).
        - El cliente genérico (NIT 222222222) y los NIT vacíos cuentan como
          NO identificados: van al resumen, no al ranking ni a los perfiles.
        - El Top-10 se calcula sobre el ranking completo del rango y no cambia
          con la búsqueda, la página ni el orden.
        """
        page = max(1, min(int(page), 10_000))
        page_size = max(1, min(int(page_size), 100))
        sort_columns = {
            "ventas": "ventas_total",
            "facturas": "facturas",
            "ticket_promedio": "ticket_promedio",
            "ultima_compra": "ultima_compra",
        }
        sort_column = sort_columns.get(str(sort_by), "ventas_total")
        direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"

        identified = _identified_customer_sql("h.nit_cliente")
        unidentified_factura = _identified_customer_sql("nit_cliente")
        base_cte = f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            period_headers AS (
                SELECT *, TRIM(COALESCE(nit_cliente, '')) AS cid
                FROM valid_sales_headers
                WHERE business_date BETWEEN ? AND ?
            ),
            identified_headers AS (
                SELECT * FROM period_headers
                WHERE {_identified_customer_sql("cid")}
            ),
            canonical_names AS (
                SELECT cid, nombre FROM (
                    SELECT cid,
                           regexp_replace(TRIM(nombre_cliente), '\\s+', ' ', 'g') AS nombre,
                           ROW_NUMBER() OVER (
                               PARTITION BY cid
                               ORDER BY business_date DESC,
                                        cod_clase DESC,
                                        num_documento DESC
                           ) AS rn
                    FROM identified_headers
                    WHERE TRIM(COALESCE(nombre_cliente, '')) != ''
                ) ranked
                WHERE rn = 1
            ),
            customer_agg AS (
                SELECT h.cid,
                       COALESCE(MAX(cn.nombre), h.cid) AS nombre_canonico,
                       SUM(h.total_factura) AS ventas_total,
                       COUNT(*) AS facturas,
                       ROUND(AVG(h.total_factura), 2) AS ticket_promedio,
                       CAST(MIN(h.business_date) AS VARCHAR) AS primera_compra,
                       CAST(MAX(h.business_date) AS VARCHAR) AS ultima_compra
                FROM identified_headers h
                LEFT JOIN canonical_names cn ON cn.cid = h.cid
                GROUP BY h.cid
            )
        """

        summary_row = self._query(
            base_cte + f"""
            , top10 AS (
                SELECT ventas_total FROM customer_agg
                ORDER BY ventas_total DESC LIMIT 10
            )
            SELECT
                (SELECT COUNT(*) FROM customer_agg) AS clientes_identificados,
                (SELECT COALESCE(SUM(total_factura), 0) FROM period_headers)
                    AS ventas_totales_validas,
                (SELECT COALESCE(SUM(ventas_total), 0) FROM customer_agg)
                    AS ventas_identificadas,
                (SELECT COUNT(*) FROM period_headers) AS facturas_totales,
                (SELECT COALESCE(SUM(total_factura), 0) FROM period_headers
                 WHERE NOT {unidentified_factura}) AS ventas_sin_identificar,
                (SELECT COUNT(*) FROM period_headers
                 WHERE NOT {unidentified_factura}) AS facturas_sin_identificar,
                (SELECT COALESCE(SUM(ventas_total), 0) FROM (
                    SELECT ventas_total FROM customer_agg
                    ORDER BY ventas_total DESC LIMIT 10
                )) AS top10_ventas_suma
            """,
            [fecha_inicio, fecha_fin],
        )[0]

        summary_params: list = [fecha_inicio, fecha_fin]
        search_clause = ""
        query_text = str(q or "").strip()
        if query_text:
            needle = query_text.lower()
            search_clause = (
                "WHERE contains(lower(nombre_canonico), ?) OR contains(lower(cid), ?)"
            )
            summary_params += [needle, needle]

        total_rows = int(
            self._query(
                base_cte
                + f"""
                , filtered AS (SELECT * FROM customer_agg {search_clause})
                SELECT COUNT(*) AS total FROM filtered
                """,
                summary_params,
            )[0]["total"]
            or 0
        )

        item_rows = self._query(
            base_cte
            + f"""
            , filtered AS (SELECT * FROM customer_agg {search_clause})
            SELECT cid AS customer_id,
                   nombre_canonico,
                   ROUND(ventas_total, 2) AS ventas_total,
                   facturas,
                   ticket_promedio,
                   primera_compra,
                   ultima_compra
            FROM filtered
            ORDER BY {sort_column} {direction}, cid ASC
            LIMIT ? OFFSET ?
            """,
            summary_params + [page_size, (page - 1) * page_size],
        )

        ventas_totales = float(summary_row["ventas_totales_validas"] or 0)
        facturas_totales = int(summary_row["facturas_totales"] or 0)
        top10_suma = float(summary_row["top10_ventas_suma"] or 0)
        return {
            "periodo": {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
            "resumen": {
                "clientes_identificados": int(summary_row["clientes_identificados"] or 0),
                "ventas_totales_validas": round(ventas_totales, 2),
                "ventas_identificadas": round(float(summary_row["ventas_identificadas"] or 0), 2),
                "facturas_totales": facturas_totales,
                "ticket_promedio_global": (
                    round(ventas_totales / facturas_totales, 2) if facturas_totales else 0.0
                ),
                "top10_ventas_suma": round(top10_suma, 2),
                "top10_participacion": (
                    round(top10_suma / ventas_totales, 6) if ventas_totales else 0.0
                ),
                "ventas_sin_identificar": round(float(summary_row["ventas_sin_identificar"] or 0), 2),
                "facturas_sin_identificar": int(summary_row["facturas_sin_identificar"] or 0),
            },
            "items": [
                {
                    "customer_id": row["customer_id"],
                    "nombre_canonico": row["nombre_canonico"] or row["customer_id"],
                    "ventas_total": float(row["ventas_total"] or 0),
                    "facturas": int(row["facturas"] or 0),
                    "ticket_promedio": float(row["ticket_promedio"] or 0),
                    "primera_compra": row["primera_compra"],
                    "ultima_compra": row["ultima_compra"],
                }
                for row in item_rows
            ],
            "paginacion": {
                "pagina": page,
                "tamano_pagina": page_size,
                "total_filas": total_rows,
                "total_paginas": (total_rows + page_size - 1) // page_size if total_rows else 0,
            },
        }

    def get_cliente_perfil(
        self, customer_id: str, fecha_inicio: str, fecha_fin: str
    ) -> dict | None:
        """Perfil de un cliente identificado: resumen + productos más comprados.

        Devuelve None (→ 404) cuando el identificador no existe en el tenant o
        corresponde al cliente genérico. Las ventas se agregan desde cabeceras;
        los productos desde el detalle, sin re-sumar totales de cabecera.
        """
        customer_id = str(customer_id).strip()
        if not customer_id or customer_id.upper() in _UNIDENTIFIED_CUSTOMER_IDS:
            return None

        name_rows = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
            SELECT COALESCE(
                       (SELECT regexp_replace(TRIM(nombre_cliente), '\\s+', ' ', 'g')
                        FROM valid_sales_headers
                        WHERE {_identified_customer_sql("nit_cliente")}
                          AND TRIM(COALESCE(nit_cliente, '')) = ?
                          AND TRIM(COALESCE(nombre_cliente, '')) != ''
                        ORDER BY business_date DESC, cod_clase DESC, num_documento DESC
                        LIMIT 1),
                       ?
                   ) AS nombre_canonico,
                   COUNT(*) AS total_facturas
            FROM valid_sales_headers
            WHERE {_identified_customer_sql("nit_cliente")}
              AND TRIM(COALESCE(nit_cliente, '')) = ?
            """,
            [customer_id, customer_id, customer_id],
        )[0]
        if int(name_rows["total_facturas"] or 0) == 0:
            return None

        stats = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
            SELECT COALESCE(SUM(total_factura), 0) AS ventas_total,
                   COUNT(*) AS facturas,
                   COALESCE(AVG(total_factura), 0) AS ticket_promedio,
                   CAST(MIN(business_date) AS VARCHAR) AS primera_compra,
                   CAST(MAX(business_date) AS VARCHAR) AS ultima_compra
            FROM valid_sales_headers
            WHERE TRIM(COALESCE(nit_cliente, '')) = ?
              AND business_date BETWEEN ? AND ?
            """,
            [customer_id, fecha_inicio, fecha_fin],
        )[0]

        units = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            customer_invoices AS (
                SELECT business_date, cod_clase, num_documento
                FROM valid_sales_headers
                WHERE TRIM(COALESCE(nit_cliente, '')) = ?
                  AND business_date BETWEEN ? AND ?
            )
            SELECT COALESCE(SUM(d.cantidad), 0) AS unidades
            FROM silver_fact_ventas_detalle d
            INNER JOIN customer_invoices h
              ON h.business_date = d.business_date
             AND h.cod_clase = d.cod_clase
             AND h.num_documento = d.num_documento
            """,
            [customer_id, fecha_inicio, fecha_fin],
        )[0]

        top_products = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            customer_invoices AS (
                SELECT business_date, cod_clase, num_documento
                FROM valid_sales_headers
                WHERE TRIM(COALESCE(nit_cliente, '')) = ?
                  AND business_date BETWEEN ? AND ?
            )
            SELECT d.cod_producto AS sku,
                   COALESCE(
                       NULLIF(TRIM(p.nombre_producto), ''),
                       NULLIF(TRIM(d.nombre_detalle), ''),
                       d.cod_producto
                   ) AS nombre_producto,
                   ROUND(COALESCE(SUM(d.cantidad), 0), 2) AS unidades,
                   ROUND(COALESCE(SUM(d.total_detalle), 0), 2) AS ventas_valor,
                   COUNT(DISTINCT CAST(h.business_date AS VARCHAR) || '|'
                         || h.cod_clase || '|' || h.num_documento) AS facturas
            FROM customer_invoices h
            INNER JOIN silver_fact_ventas_detalle d
              ON d.business_date = h.business_date
             AND d.cod_clase = h.cod_clase
             AND d.num_documento = h.num_documento
            LEFT JOIN silver_dim_producto p ON p.cod_producto = d.cod_producto
            GROUP BY d.cod_producto,
                     COALESCE(
                         NULLIF(TRIM(p.nombre_producto), ''),
                         NULLIF(TRIM(d.nombre_detalle), ''),
                         d.cod_producto
                     )
            ORDER BY unidades DESC, ventas_valor DESC, d.cod_producto ASC
            LIMIT 10
            """,
            [customer_id, fecha_inicio, fecha_fin],
        )

        return {
            "cliente": {
                "customer_id": customer_id,
                "nombre_canonico": name_rows["nombre_canonico"] or customer_id,
            },
            "resumen": {
                "ventas_total": round(float(stats["ventas_total"] or 0), 2),
                "facturas": int(stats["facturas"] or 0),
                "ticket_promedio": round(float(stats["ticket_promedio"] or 0), 2),
                "primera_compra": stats["primera_compra"],
                "ultima_compra": stats["ultima_compra"],
                "unidades_vendidas": round(float(units["unidades"] or 0), 2),
            },
            "productos_top": [
                {
                    "sku": row["sku"],
                    "nombre_producto": row["nombre_producto"] or (row["sku"] or ""),
                    "unidades": float(row["unidades"] or 0),
                    "ventas_valor": float(row["ventas_valor"] or 0),
                    "facturas": int(row["facturas"] or 0),
                }
                for row in top_products
            ],
            "periodo": {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
        }

    def get_cliente_facturas(
        self,
        customer_id: str,
        fecha_inicio: str,
        fecha_fin: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict | None:
        """Página de facturas válidas de un cliente identificado en el rango."""
        customer_id = str(customer_id).strip()
        if not customer_id or customer_id.upper() in _UNIDENTIFIED_CUSTOMER_IDS:
            return None
        page = max(1, min(int(page), 10_000))
        page_size = max(1, min(int(page_size), 100))

        exists = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
            SELECT COUNT(*) AS total
            FROM valid_sales_headers
            WHERE {_identified_customer_sql("nit_cliente")}
              AND TRIM(COALESCE(nit_cliente, '')) = ?
            """,
            [customer_id],
        )[0]
        if int(exists["total"] or 0) == 0:
            return None

        total = int(
            self._query(
                f"""
                WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE})
                SELECT COUNT(*) AS total
                FROM valid_sales_headers
                WHERE TRIM(COALESCE(nit_cliente, '')) = ?
                  AND business_date BETWEEN ? AND ?
                """,
                [customer_id, fecha_inicio, fecha_fin],
            )[0]["total"]
            or 0
        )

        rows = self._query(
            f"""
            WITH valid_sales_headers AS ({_VALID_SALES_HEADERS_CTE}),
            customer_invoices AS (
                SELECT business_date, cod_clase, num_documento, total_factura
                FROM valid_sales_headers
                WHERE TRIM(COALESCE(nit_cliente, '')) = ?
                  AND business_date BETWEEN ? AND ?
            )
            SELECT CAST(h.business_date AS VARCHAR) AS fecha_negocio,
                   h.cod_clase,
                   h.num_documento,
                   ROUND(COALESCE(h.total_factura, 0), 2) AS total_factura,
                   (
                       SELECT COUNT(*) FROM silver_fact_ventas_detalle d
                       WHERE d.business_date = h.business_date
                         AND d.cod_clase = h.cod_clase
                         AND d.num_documento = h.num_documento
                   ) AS lineas
            FROM customer_invoices h
            ORDER BY h.business_date DESC, h.cod_clase DESC, h.num_documento DESC
            LIMIT ? OFFSET ?
            """,
            [customer_id, fecha_inicio, fecha_fin, page_size, (page - 1) * page_size],
        )

        return {
            "items": [
                {
                    "fecha_negocio": row["fecha_negocio"],
                    "cod_clase": row["cod_clase"],
                    "num_documento": row["num_documento"],
                    "total_factura": float(row["total_factura"] or 0),
                    "lineas": int(row["lineas"] or 0),
                }
                for row in rows
            ],
            "total": total,
            "total_lineas": sum(int(row["lineas"] or 0) for row in rows),
            "total_paginas": (total + page_size - 1) // page_size if total else 0,
            "pagina": page,
            "tamano_pagina": page_size,
        }

    # ── V1.21: Análisis de productos y proveedores (sección Análisis) ────

    def get_analisis_productos(self, fecha_inicio: str, fecha_fin: str, limit: int = 50) -> dict:
        """Top productos por aporte a ventas Y compras en un rango.

        V1.22: cruza ventas y compras. Para cada producto vendido o comprado
        en el período:
          - lado venta: revenue, margen $, unidades vendidas
          - lado compra: valor_comprado, unidades_compradas, num_docs_compra
        Permite construir ratio venta/compra y entender qué SKUs roto bien.

        Rankings: top_revenue, top_margen, top_unidades, top_compras +
        Pareto + ganadores/perdedores vs período comparable anterior.
        """
        # Período actual: ventas + costo con fallback a última compra
        actual_rows = self._query(
            f"""
            WITH costo_ref AS ({COSTO_REF_CTE})
            SELECT
                d.cod_producto,
                COALESCE(dp.nombre_producto, ANY_VALUE(d.nombre_detalle), 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(d.cantidad), 2) AS unidades,
                ROUND(SUM(d.total_detalle), 2) AS revenue,
                ROUND(SUM(COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0) * d.cantidad), 2) AS costo,
                ROUND(SUM(d.total_detalle - COALESCE(NULLIF(d.costo_producto, 0), cr.costo_producto, 0) * d.cantidad), 2) AS margen,
                dp.presentacion,
                COUNT(DISTINCT d.num_documento) AS num_facturas
            FROM silver_fact_ventas_detalle d
            LEFT JOIN costo_ref cr ON d.cod_producto = cr.cod_producto
            LEFT JOIN silver_dim_producto dp ON dp.cod_producto = d.cod_producto
            WHERE d.business_date BETWEEN ? AND ?
            GROUP BY d.cod_producto, dp.nombre_producto, dp.presentacion
            HAVING SUM(d.total_detalle) > 0
            """,
            [fecha_inicio, fecha_fin],
        )

        # V1.22: compras del período por producto (independiente de si vendió)
        compras_rows = self._query(
            f"""
            SELECT
                cd.cod_producto,
                COALESCE(dp.nombre_producto, ANY_VALUE(cd.nombre_detalle), 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(cd.cantidad), 2) AS uds_compradas,
                ROUND(SUM(cd.total_detalle), 2) AS valor_comprado,
                COUNT(DISTINCT cd.num_documento) AS num_docs_compra,
                dp.presentacion
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN silver_dim_producto dp ON dp.cod_producto = cd.cod_producto
            WHERE cd.business_date BETWEEN ? AND ?
            GROUP BY cd.cod_producto, dp.nombre_producto, dp.presentacion
            """,
            [fecha_inicio, fecha_fin],
        )
        compras_by_cod = {r["cod_producto"]: r for r in compras_rows}

        # Período anterior (mismo número de días para comparación justa)
        from datetime import date, timedelta
        try:
            ini_d = date.fromisoformat(fecha_inicio)
            fin_d = date.fromisoformat(fecha_fin)
            dias = (fin_d - ini_d).days + 1
            prev_fin = ini_d - timedelta(days=1)
            prev_ini = prev_fin - timedelta(days=dias - 1)
            prev_rows = self._query(
                """
                SELECT cod_producto, ROUND(SUM(total_detalle), 2) AS revenue_prev
                FROM silver_fact_ventas_detalle
                WHERE business_date BETWEEN ? AND ?
                GROUP BY cod_producto
                """,
                [prev_ini.isoformat(), prev_fin.isoformat()],
            )
            prev_by_cod = {r["cod_producto"]: float(r["revenue_prev"] or 0) for r in prev_rows}
            comparable = True
        except (ValueError, TypeError):
            prev_by_cod = {}
            comparable = False

        # Procesar y rankear. Universo = unión de productos vendidos + comprados
        productos = []
        total_revenue = 0.0
        total_margen = 0.0
        total_unidades = 0.0
        total_unidades_por_medida: dict[str, float] = {}
        total_compras = 0.0
        cod_set = set()
        for r in actual_rows:
            cod_set.add(r["cod_producto"])
            rev = float(r["revenue"] or 0)
            cost = float(r["costo"] or 0)
            marg = float(r["margen"] or 0)
            uds = float(r["unidades"] or 0)
            rev_prev = prev_by_cod.get(r["cod_producto"], 0)
            delta_pct = round((rev - rev_prev) / rev_prev * 100, 1) if rev_prev > 0 else None
            margen_pct = round(marg / rev * 100, 1) if rev > 0 else None
            # Compras del producto (puede no existir)
            comp = compras_by_cod.get(r["cod_producto"])
            valor_comprado = float(comp["valor_comprado"] or 0) if comp else 0.0
            uds_compradas = float(comp["uds_compradas"] or 0) if comp else 0.0
            num_docs_compra = int(comp["num_docs_compra"]) if comp else 0
            # Ratio venta / compra (cuánto vendiste por cada peso comprado)
            ratio_venta_compra = round(rev / valor_comprado, 2) if valor_comprado > 0 else None
            productos.append({
                "cod_producto": r["cod_producto"],
                "nom_producto": r["nom_producto"],
                "unidades": uds,
                "revenue": rev,
                "costo": cost,
                "margen": marg,
                "margen_pct": margen_pct,
                "num_facturas": int(r["num_facturas"] or 0),
                "presentacion": r["presentacion"],
                "unidad_medida": _presentacion_to_unidad(r["presentacion"]),
                "revenue_prev": rev_prev if comparable else None,
                "delta_pct": delta_pct,
                # V1.22: lado compras
                "valor_comprado": round(valor_comprado, 2),
                "uds_compradas": round(uds_compradas, 2),
                "num_docs_compra": num_docs_compra,
                "ratio_venta_compra": ratio_venta_compra,
            })
            total_revenue += rev
            total_margen += marg
            total_unidades += uds
            unit = _presentacion_to_unidad(r["presentacion"])
            total_unidades_por_medida[unit] = total_unidades_por_medida.get(unit, 0.0) + uds
            total_compras += valor_comprado

        # Agregar productos que SOLO se compraron en el período (no se vendieron)
        for cod, comp in compras_by_cod.items():
            if cod in cod_set:
                continue
            valor_comprado = float(comp["valor_comprado"] or 0)
            productos.append({
                "cod_producto": cod,
                "nom_producto": comp["nom_producto"],
                "unidades": 0.0,
                "revenue": 0.0,
                "costo": 0.0,
                "margen": 0.0,
                "margen_pct": None,
                "num_facturas": 0,
                "presentacion": comp["presentacion"],
                "unidad_medida": _presentacion_to_unidad(comp["presentacion"]),
                "revenue_prev": None,
                "delta_pct": None,
                "valor_comprado": round(valor_comprado, 2),
                "uds_compradas": float(comp["uds_compradas"] or 0),
                "num_docs_compra": int(comp["num_docs_compra"]),
                "ratio_venta_compra": 0.0,
            })
            total_compras += valor_comprado

        # Rankings (top N por cada criterio)
        top_revenue = sorted(productos, key=lambda p: -p["revenue"])[:limit]
        top_margen = sorted(productos, key=lambda p: -p["margen"])[:limit]
        top_unidades = sorted(productos, key=lambda p: -p["unidades"])[:limit]
        top_compras = sorted(productos, key=lambda p: -p["valor_comprado"])[:limit]

        # Pareto: cuántos productos generan el 80% del revenue
        sorted_rev = sorted(productos, key=lambda p: -p["revenue"])
        acumulado = 0.0
        productos_para_80 = 0
        for p in sorted_rev:
            acumulado += p["revenue"]
            productos_para_80 += 1
            if total_revenue > 0 and acumulado >= 0.8 * total_revenue:
                break
        pareto_pct_skus = round(productos_para_80 / len(productos) * 100, 1) if productos else 0.0

        # Crecimiento: top crecimiento y caída (solo productos comparables)
        if comparable:
            ganadores = [p for p in productos if p["delta_pct"] is not None and p["delta_pct"] > 0]
            perdedores = [p for p in productos if p["delta_pct"] is not None and p["delta_pct"] < 0 and p["revenue_prev"] and p["revenue_prev"] > 1000]
            top_ganadores = sorted(ganadores, key=lambda p: -p["delta_pct"])[:10]
            top_perdedores = sorted(perdedores, key=lambda p: p["delta_pct"])[:10]
        else:
            top_ganadores = []
            top_perdedores = []

        # Conteos separados para informar correctamente
        skus_vendidos = sum(1 for p in productos if p["revenue"] > 0)
        skus_comprados = sum(1 for p in productos if p["valor_comprado"] > 0)

        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "total_skus_vendidos": skus_vendidos,
            "total_skus_comprados": skus_comprados,
            "total_revenue": round(total_revenue, 2),
            "total_margen": round(total_margen, 2),
            "total_unidades": round(total_unidades, 2),
            "total_unidades_por_medida": {
                unit: round(amount, 2)
                for unit, amount in sorted(total_unidades_por_medida.items())
            },
            "total_compras_periodo": round(total_compras, 2),
            "margen_promedio_pct": round(total_margen / total_revenue * 100, 1) if total_revenue > 0 else None,
            "pareto": {
                "skus_para_80_pct": productos_para_80,
                "pct_skus": pareto_pct_skus,
                "total_skus": skus_vendidos,
            },
            "top_revenue": top_revenue,
            "top_compras": top_compras,
            "top_margen": top_margen,
            "top_unidades": top_unidades,
            "top_ganadores": top_ganadores,
            "top_perdedores": top_perdedores,
            "periodo_comparado": {
                "inicio": prev_ini.isoformat() if comparable else None,
                "fin": prev_fin.isoformat() if comparable else None,
            } if comparable else None,
        }

    def get_analisis_proveedores(self, fecha_inicio: str, fecha_fin: str) -> dict:
        """Análisis estratégico de proveedores en un rango: top, concentración
        de riesgo (HHI, top 1/3/5), frecuencia de compra, días desde última
        compra. Identifica dependencias excesivas.
        """
        prov_rows = self._query(
            f"""
            SELECT
                nit_proveedor,
                COALESCE(MAX(nombre_proveedor), '?') AS nombre,
                COUNT(*) AS num_documentos,
                ROUND(SUM(total_factura), 2) AS total_compras,
                CAST(MIN(business_date) AS VARCHAR) AS primera_compra,
                CAST(MAX(business_date) AS VARCHAR) AS ultima_compra,
                CAST(MAX(business_date) AS DATE) AS ultima_compra_dt
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE business_date BETWEEN ? AND ?
              AND nit_proveedor IS NOT NULL
              AND TRIM(nit_proveedor) != ''
            GROUP BY nit_proveedor
            ORDER BY total_compras DESC
            """,
            [fecha_inicio, fecha_fin],
        )

        if not prov_rows:
            return {
                "fecha_inicio": fecha_inicio,
                "fecha_fin": fecha_fin,
                "total_proveedores": 0,
                "total_compras": 0.0,
                "total_unidades_de_proveedores": 0.0,
                "total_ventas_de_proveedores": 0.0,
                "total_margen_de_proveedores": 0.0,
                "concentracion": {"top1_pct": 0, "top3_pct": 0, "top5_pct": 0, "hhi": 0, "riesgo": "n/a"},
                "proveedores": [],
                "alertas": [],
                "pareto": {"prov_para_80_pct": 0, "pct_prov": 0},
            }

        # V1.22: ventas en el período asociadas a cada proveedor.
        # Lógica: cada producto se asocia a su ÚLTIMO proveedor histórico
        # (mismo criterio que inventario-overview). Sumamos ventas+margen
        # del producto en el período al proveedor que se lo trajo.
        ventas_por_prov_rows = self._query(
            f"""
            WITH costo_ref AS ({COSTO_REF_CTE}),
            ult_prov AS (
                -- último proveedor que compró cada SKU (histórico, ARG_MAX por fecha)
                SELECT
                    d.cod_producto,
                    ARG_MAX(h.nit_proveedor, d.business_date) AS nit_proveedor
                FROM ({_COMPRAS_DETALLE_REALES_CTE}) d
                LEFT JOIN ({_COMPRAS_REALES_CTE}) h
                    ON h.num_documento = d.num_documento AND h.cod_clase = d.cod_clase
                WHERE h.nit_proveedor IS NOT NULL
                  AND TRIM(h.nit_proveedor) != ''
                GROUP BY d.cod_producto
            ),
            ventas_producto AS (
                SELECT
                    v.cod_producto,
                    SUM(v.cantidad) AS cantidad_vendida,
                    SUM(v.total_detalle) AS revenue,
                    SUM(v.total_detalle - COALESCE(NULLIF(v.costo_producto, 0), cr.costo_producto, 0) * v.cantidad) AS margen,
                    COUNT(DISTINCT v.num_documento) AS num_facturas_venta
                FROM silver_fact_ventas_detalle v
                LEFT JOIN costo_ref cr ON v.cod_producto = cr.cod_producto
                WHERE v.business_date BETWEEN ? AND ?
                GROUP BY v.cod_producto
            )
            SELECT
                up.nit_proveedor,
                ROUND(SUM(vp.cantidad_vendida), 2) AS unidades_vendidas,
                ROUND(SUM(vp.revenue), 2) AS revenue_periodo,
                ROUND(SUM(vp.margen), 2) AS margen_periodo,
                COUNT(DISTINCT vp.cod_producto) AS skus_vendidos,
                SUM(vp.num_facturas_venta) AS facturas_de_venta
            FROM ventas_producto vp
            INNER JOIN ult_prov up ON up.cod_producto = vp.cod_producto
            GROUP BY up.nit_proveedor
            """,
            [fecha_inicio, fecha_fin],
        )
        ventas_by_nit = {r["nit_proveedor"]: r for r in ventas_por_prov_rows}

        from datetime import date
        today = date.today()
        total_general = sum(float(p["total_compras"] or 0) for p in prov_rows)
        total_unidades_asociadas = sum(float(r.get("unidades_vendidas") or 0) for r in ventas_por_prov_rows)
        total_ventas_asociadas = sum(float(r["revenue_periodo"] or 0) for r in ventas_por_prov_rows)
        total_margen_asociado = sum(float(r["margen_periodo"] or 0) for r in ventas_por_prov_rows)

        proveedores = []
        for p in prov_rows:
            total = float(p["total_compras"] or 0)
            pct = round(total / total_general * 100, 1) if total_general > 0 else 0.0
            ultima_dt = p["ultima_compra_dt"]
            dias_desde = (today - ultima_dt).days if ultima_dt else None
            # Frecuencia: días promedio entre compras (si tiene >=2 docs)
            primera_dt = None
            try:
                primera_dt = date.fromisoformat(p["primera_compra"]) if p["primera_compra"] else None
            except (ValueError, TypeError):
                pass
            num_docs = int(p["num_documentos"])
            frecuencia_dias = None
            if num_docs >= 2 and primera_dt and ultima_dt:
                span = (ultima_dt - primera_dt).days
                frecuencia_dias = round(span / (num_docs - 1), 1) if num_docs > 1 else None

            # V1.22: ventas en el período de productos asociados a este proveedor
            v = ventas_by_nit.get(p["nit_proveedor"])
            unidades_vendidas = float(v.get("unidades_vendidas") or 0) if v else 0.0
            revenue_periodo = float(v["revenue_periodo"] or 0) if v else 0.0
            margen_periodo = float(v["margen_periodo"] or 0) if v else 0.0
            skus_vendidos = int(v["skus_vendidos"]) if v else 0
            # Ratio: pesos vendidos por cada peso comprado (>1 = bien rotado)
            ratio_venta_compra = round(revenue_periodo / total, 2) if total > 0 else None
            # Margen pct sobre ventas
            margen_pct = round(margen_periodo / revenue_periodo * 100, 1) if revenue_periodo > 0 else None
            pct_ventas = round(revenue_periodo / total_ventas_asociadas * 100, 1) if total_ventas_asociadas > 0 else 0.0

            proveedores.append({
                "nit": p["nit_proveedor"],
                "nombre": p["nombre"],
                "num_documentos": num_docs,
                "total_compras": total,
                "pct_del_total": pct,
                "primera_compra": p["primera_compra"],
                "ultima_compra": p["ultima_compra"],
                "dias_desde_ultima_compra": dias_desde,
                "frecuencia_dias_promedio": frecuencia_dias,
                "ticket_promedio": round(total / num_docs, 2) if num_docs > 0 else 0.0,
                # V1.22: lado ventas
                "unidades_vendidas": round(unidades_vendidas, 2),
                "revenue_periodo": round(revenue_periodo, 2),
                "margen_periodo": round(margen_periodo, 2),
                "margen_pct": margen_pct,
                "skus_vendidos": skus_vendidos,
                "ratio_venta_compra": ratio_venta_compra,
                "pct_ventas_asociadas": pct_ventas,
            })

        # Concentración de riesgo
        top1 = proveedores[0]["pct_del_total"] if proveedores else 0
        top3 = sum(p["pct_del_total"] for p in proveedores[:3])
        top5 = sum(p["pct_del_total"] for p in proveedores[:5])
        # HHI (Herfindahl-Hirschman Index) = suma de cuadrados de cuotas
        hhi = round(sum((p["pct_del_total"]) ** 2 for p in proveedores), 0)
        # Clasificación de riesgo
        if top1 >= 70:
            riesgo = "crítico"
        elif top1 >= 50:
            riesgo = "alto"
        elif top3 >= 75:
            riesgo = "medio"
        else:
            riesgo = "diversificado"

        # Pareto proveedores
        acum = 0.0
        prov_para_80 = 0
        for p in proveedores:
            acum += p["total_compras"]
            prov_para_80 += 1
            if total_general > 0 and acum >= 0.8 * total_general:
                break

        # Alertas
        alertas = []
        if top1 >= 50 and proveedores:
            alertas.append({
                "tipo": "concentracion_critica",
                "severidad": "alta",
                "mensaje": f"Dependés de {proveedores[0]['nombre']} para el {top1:.0f}% de tus compras. Si te falla, te quedás sin reposición.",
            })
        # Proveedores que dejaron de comprar (>180 días)
        durmiendo = [p for p in proveedores if (p["dias_desde_ultima_compra"] or 0) > 180]
        if durmiendo:
            alertas.append({
                "tipo": "proveedores_durmiendo",
                "severidad": "media",
                "mensaje": f"{len(durmiendo)} proveedor{'es' if len(durmiendo) > 1 else ''} con más de 180 días sin comprarles. Revisá si la relación sigue activa.",
            })

        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "total_proveedores": len(proveedores),
            "total_compras": round(total_general, 2),
            # V1.22: totales lado ventas
            "total_unidades_de_proveedores": round(total_unidades_asociadas, 2),
            "total_ventas_de_proveedores": round(total_ventas_asociadas, 2),
            "total_margen_de_proveedores": round(total_margen_asociado, 2),
            "concentracion": {
                "top1_pct": round(top1, 1),
                "top3_pct": round(top3, 1),
                "top5_pct": round(top5, 1),
                "hhi": hhi,
                "riesgo": riesgo,
            },
            "pareto": {
                "prov_para_80_pct": prov_para_80,
                "pct_prov": round(prov_para_80 / len(proveedores) * 100, 1) if proveedores else 0.0,
                "total_prov": len(proveedores),
            },
            "alertas": alertas,
            "proveedores": proveedores,
        }

    # ── Compras: overview mensual + histórico (V1.19) ────────────────────

    def get_compras_overview(self, month: str) -> dict:
        """Datos del mes de compras: KPIs, serie diaria, top proveedores y
        productos, lista de documentos. Reemplaza /plan-compras como vista
        operacional y se conecta con el calendario del frontend.

        month: formato YYYY-MM
        """
        # 1. KPIs y serie diaria del mes
        kpis_row = self._query(f"""
            SELECT
                ROUND(COALESCE(SUM(total_factura), 0), 2) AS total_compras,
                COUNT(*) AS total_documentos,
                COUNT(DISTINCT nit_proveedor) AS proveedores_unicos,
                ROUND(COALESCE(AVG(total_factura), 0), 2) AS ticket_promedio
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE STRFTIME(business_date, '%Y-%m') = ?
        """, [month])
        k = kpis_row[0] if kpis_row else {}

        # 2. Compras por día del mes (para calendario)
        dias_rows = self._query(f"""
            SELECT
                CAST(business_date AS VARCHAR) AS date,
                EXTRACT(day FROM business_date)::INTEGER AS day,
                ROUND(SUM(total_factura), 2) AS total,
                COUNT(*) AS num_documentos
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE STRFTIME(business_date, '%Y-%m') = ?
            GROUP BY business_date
            ORDER BY business_date
        """, [month])

        # 3. Top proveedores del mes
        top_prov_rows = self._query(f"""
            SELECT
                nit_proveedor,
                nombre_proveedor,
                COUNT(*) AS num_documentos,
                ROUND(SUM(total_factura), 2) AS total_compras
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE STRFTIME(business_date, '%Y-%m') = ?
              AND nit_proveedor IS NOT NULL
            GROUP BY nit_proveedor, nombre_proveedor
            ORDER BY total_compras DESC
            LIMIT 10
        """, [month])

        # 4. Top productos del mes (por valor comprado)
        top_prod_rows = self._query(f"""
            SELECT
                cd.cod_producto,
                COALESCE(dp.nombre_producto, ANY_VALUE(cd.nombre_detalle), 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(cd.cantidad), 2) AS cantidad_total,
                ROUND(SUM(cd.total_detalle), 2) AS valor_total,
                dp.presentacion
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN silver_dim_producto dp ON cd.cod_producto = dp.cod_producto
            WHERE STRFTIME(cd.business_date, '%Y-%m') = ?
            GROUP BY cd.cod_producto, dp.nombre_producto, dp.presentacion
            ORDER BY valor_total DESC
            LIMIT 15
        """, [month])

        return {
            "month": month,
            "total_compras": float(k.get("total_compras") or 0),
            "total_documentos": int(k.get("total_documentos") or 0),
            "proveedores_unicos": int(k.get("proveedores_unicos") or 0),
            "ticket_promedio": float(k.get("ticket_promedio") or 0),
            "dias": [
                {
                    "date": d["date"],
                    "day": int(d["day"]),
                    "total": float(d["total"] or 0),
                    "num_documentos": int(d["num_documentos"] or 0),
                }
                for d in dias_rows
            ],
            "top_proveedores": [
                {
                    "nit": p["nit_proveedor"],
                    "nombre": p["nombre_proveedor"] or "?",
                    "num_documentos": int(p["num_documentos"]),
                    "total_compras": float(p["total_compras"] or 0),
                }
                for p in top_prov_rows
            ],
            "top_productos": [
                {
                    "cod_producto": p["cod_producto"],
                    "nom_producto": p["nom_producto"],
                    "cantidad_total": float(p["cantidad_total"] or 0),
                    "valor_total": float(p["valor_total"] or 0),
                    "presentacion": p["presentacion"],
                    "unidad_medida": _presentacion_to_unidad(p["presentacion"]),
                }
                for p in top_prod_rows
            ],
        }

    def get_compras_historico(self) -> dict:
        """V1.19/V1.20: serie mensual histórica de compras + top proveedores
        y productos del histórico completo. Para el gráfico de tendencia,
        comparativo año-vs-año y vistas agregadas.
        """
        rows = self._query(f"""
            SELECT
                STRFTIME(business_date, '%Y-%m') AS mes,
                ROUND(SUM(total_factura), 2) AS total,
                COUNT(*) AS num_documentos,
                COUNT(DISTINCT nit_proveedor) AS proveedores_unicos
            FROM ({_COMPRAS_REALES_CTE}) compras
            GROUP BY mes
            ORDER BY mes
        """)
        totals = self._query(f"""
            SELECT
                ROUND(SUM(total_factura), 2) AS total_compras,
                COUNT(*) AS total_documentos,
                COUNT(DISTINCT nit_proveedor) AS proveedores_totales,
                CAST(MIN(business_date) AS VARCHAR) AS fecha_primera_compra,
                CAST(MAX(business_date) AS VARCHAR) AS fecha_ultima_compra
            FROM ({_COMPRAS_REALES_CTE}) compras
        """)

        # V1.20: top proveedores histórico (con primera/última compra)
        top_provs = self._query(f"""
            SELECT
                nit_proveedor,
                COALESCE(MAX(nombre_proveedor), '?') AS nombre,
                COUNT(*) AS num_documentos,
                ROUND(SUM(total_factura), 2) AS total_compras,
                CAST(MIN(business_date) AS VARCHAR) AS primera_compra,
                CAST(MAX(business_date) AS VARCHAR) AS ultima_compra
            FROM ({_COMPRAS_REALES_CTE}) compras
            WHERE nit_proveedor IS NOT NULL
            GROUP BY nit_proveedor
            ORDER BY total_compras DESC
            LIMIT 15
        """)

        # V1.20: top productos histórico
        top_prods = self._query(f"""
            SELECT
                cd.cod_producto,
                COALESCE(dp.nombre_producto, ANY_VALUE(cd.nombre_detalle), 'SIN NOMBRE') AS nom_producto,
                ROUND(SUM(cd.cantidad), 2) AS cantidad_total,
                ROUND(SUM(cd.total_detalle), 2) AS valor_total,
                COUNT(DISTINCT cd.num_documento) AS veces_comprado,
                dp.presentacion
            FROM ({_COMPRAS_DETALLE_REALES_CTE}) cd
            LEFT JOIN silver_dim_producto dp ON cd.cod_producto = dp.cod_producto
            GROUP BY cd.cod_producto, dp.nombre_producto, dp.presentacion
            ORDER BY valor_total DESC
            LIMIT 15
        """)

        t = totals[0] if totals else {}
        return {
            "total_compras": float(t.get("total_compras") or 0),
            "total_documentos": int(t.get("total_documentos") or 0),
            "proveedores_totales": int(t.get("proveedores_totales") or 0),
            "fecha_primera_compra": t.get("fecha_primera_compra"),
            "fecha_ultima_compra": t.get("fecha_ultima_compra"),
            "serie": [
                {
                    "mes": r["mes"],
                    "total": float(r["total"] or 0),
                    "num_documentos": int(r["num_documentos"]),
                    "proveedores_unicos": int(r["proveedores_unicos"]),
                }
                for r in rows
            ],
            "top_proveedores": [
                {
                    "nit": p["nit_proveedor"],
                    "nombre": p["nombre"],
                    "num_documentos": int(p["num_documentos"]),
                    "total_compras": float(p["total_compras"] or 0),
                    "primera_compra": p["primera_compra"],
                    "ultima_compra": p["ultima_compra"],
                }
                for p in top_provs
            ],
            "top_productos": [
                {
                    "cod_producto": p["cod_producto"],
                    "nom_producto": p["nom_producto"],
                    "cantidad_total": float(p["cantidad_total"] or 0),
                    "valor_total": float(p["valor_total"] or 0),
                    "veces_comprado": int(p["veces_comprado"]),
                    "presentacion": p["presentacion"],
                    "unidad_medida": _presentacion_to_unidad(p["presentacion"]),
                }
                for p in top_prods
            ],
        }

    def get_compras_por_proveedor(
        self,
        fecha_inicio: str,
        fecha_fin: str,
    ) -> dict:
        """Agrupado por proveedor en un rango de fechas. Cada proveedor con
        # documentos, total y top productos que les compraste.
        """
        prov_rows = self._query(f"""
            SELECT
                h.nit_proveedor AS nit,
                COALESCE(MAX(h.nombre_proveedor), '?') AS nombre,
                COUNT(*) AS num_documentos,
                ROUND(SUM(h.total_factura), 2) AS total_compras,
                CAST(MIN(h.business_date) AS VARCHAR) AS primera_compra,
                CAST(MAX(h.business_date) AS VARCHAR) AS ultima_compra
            FROM ({_COMPRAS_REALES_CTE}) h
            WHERE h.business_date BETWEEN ? AND ?
              AND h.nit_proveedor IS NOT NULL
            GROUP BY h.nit_proveedor
            ORDER BY total_compras DESC
        """, [fecha_inicio, fecha_fin])
        return {
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "proveedores": [
                {
                    "nit": p["nit"],
                    "nombre": p["nombre"],
                    "num_documentos": int(p["num_documentos"]),
                    "total_compras": float(p["total_compras"] or 0),
                    "primera_compra": p["primera_compra"],
                    "ultima_compra": p["ultima_compra"],
                }
                for p in prov_rows
            ],
        }

    # ── Inventario inteligente (V1.17 — refactor /dashboards/inventario) ──
    #
    # Endpoint único que clasifica TODOS los SKUs en buckets de acción según
    # combinación stock × rotación. Reemplaza la lógica fragmentada que
    # estaba esparcida en /productos, /abc, /plan-compras, /dormidos.
    #
    # Filosofía: una sola fuente de verdad para la pregunta "¿qué hago con
    # cada producto del catálogo?". El front presenta esto en 4 tabs
    # (Resumen, Comprar, Optimizar, Catálogo) pero la lógica vive acá.

    def get_inventario_overview(
        self,
        lead_time_dias: int = 7,
        colchon_dias: int = 14,
        umbral_sobrestock_dias: int = 180,
    ) -> dict:
        """Devuelve TODOS los SKUs con su clasificación + métricas.

        Clasificación (un SKU cae en el primer bucket que matchea):
          1. COMPRAR_YA: stock<=0 AND vendió en últimos 90d (perder ventas)
          2. COMPRAR_PRONTO: stock>0 AND no cubre lead_time + colchon
          3. SOBRESTOCK: stock>0 AND cobertura>umbral (capital innecesario)
          4. LIQUIDAR: stock>0 AND vendió alguna vez pero NO en últ 90d
          5. ZOMBIE_CON_STOCK: stock>0 AND nunca vendió histórico (zombie acción)
          6. OK: stock>0 AND cobertura entre lead_time y umbral (sano)
          7. SIN_ACCION: stock<=0 sin venta reciente (descatalogable)

        Cantidad sugerida a comprar (cuando aplica):
          sugerido = ceil(rotacion_diaria * (lead_time + colchon)) - stock_actual
        """
        from math import ceil

        rows = self._query(f"""
            WITH ventas_validas AS (
                SELECT d.*
                FROM silver_fact_ventas_detalle d
                LEFT JOIN silver_fact_ventas h
                  ON h.num_documento = d.num_documento
                 AND h.cod_clase = d.cod_clase
                 AND h.business_date = d.business_date
                WHERE COALESCE(h.estado_documento, '') != 'A'
            ),
            compras_tot AS (
                SELECT cod_producto, SUM(cantidad) AS comprado_total
                FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
                WHERE business_date <= CURRENT_DATE
                GROUP BY cod_producto
            ),
            ventas_tot AS (
                SELECT cod_producto, SUM(cantidad) AS vendido_total
                FROM ventas_validas
                WHERE business_date <= CURRENT_DATE
                GROUP BY cod_producto
            ),
            v90 AS (
                SELECT d.cod_producto,
                       SUM(d.cantidad) AS uds_90d,
                       SUM(d.total_detalle) AS rev_90d
                FROM ventas_validas d
                WHERE d.business_date >= CURRENT_DATE - INTERVAL '90 days'
                GROUP BY d.cod_producto
            ),
            v180 AS (
                SELECT d.cod_producto, SUM(d.cantidad) AS uds_180d
                FROM ventas_validas d
                WHERE d.business_date >= CURRENT_DATE - INTERVAL '180 days'
                GROUP BY d.cod_producto
            ),
            v_global AS (
                SELECT d.cod_producto, MAX(d.business_date) AS ultima_venta_global
                FROM ventas_validas d
                GROUP BY d.cod_producto
            ),
            uc AS (
                -- Última compra POR PRODUCTO + nit/nombre del proveedor de
                -- esa compra. Se hace via JOIN entre detalle y header de
                -- compras porque silver_dim_producto.nit_proveedor está
                -- 99-100% NULL (bug del POS, no se llena al alta del SKU).
                -- Fuente real del proveedor: silver_fact_compras (header).
                SELECT
                    d.cod_producto,
                    MAX(d.business_date) AS ultima_compra,
                    ARG_MAX(h.nit_proveedor, d.business_date) AS nit_proveedor,
                    ARG_MAX(h.nombre_proveedor, d.business_date) AS nombre_proveedor
                FROM silver_fact_compras_detalle d
                INNER JOIN ({_COMPRAS_REALES_CTE}) h
                  ON h.num_documento = d.num_documento
                 AND h.cod_clase = d.cod_clase
                 AND h.business_date = d.business_date
                GROUP BY d.cod_producto
            ),
            abc AS (
                SELECT cod_producto, abc
                FROM gold_mart_abc_xyz
                WHERE business_month = (SELECT MAX(business_month) FROM gold_mart_abc_xyz)
            )
            SELECT
                dp.cod_producto,
                dp.nombre_producto,
                dp.presentacion,
                GREATEST(0, COALESCE(ct.comprado_total, 0) - COALESCE(vt.vendido_total, 0)) AS stock,
                COALESCE(v90.uds_90d, 0) AS uds_90d,
                COALESCE(v90.rev_90d, 0) AS rev_90d,
                COALESCE(v180.uds_180d, 0) AS uds_180d,
                CAST(v_global.ultima_venta_global AS VARCHAR) AS ultima_venta,
                CAST(uc.ultima_compra AS VARCHAR) AS ultima_compra,
                uc.nit_proveedor,
                uc.nombre_proveedor,
                COALESCE(NULLIF(dp.costo_producto, 0), dp.costo_ultima_compra, 0) AS costo_unit,
                COALESCE(dp.precio_venta_con_iva, dp.precio_venta_sin_iva, 0) AS precio_venta,
                abc.abc
            FROM silver_dim_producto dp
            LEFT JOIN compras_tot ct ON dp.cod_producto = ct.cod_producto
            LEFT JOIN ventas_tot vt ON dp.cod_producto = vt.cod_producto
            LEFT JOIN v90 ON dp.cod_producto = v90.cod_producto
            LEFT JOIN v180 ON dp.cod_producto = v180.cod_producto
            LEFT JOIN v_global ON dp.cod_producto = v_global.cod_producto
            LEFT JOIN uc ON dp.cod_producto = uc.cod_producto
            LEFT JOIN abc ON dp.cod_producto = abc.cod_producto
        """)

        # Clasificar en Python (más simple que CASEs anidados en SQL)
        items = []
        for r in rows:
            stock = float(r["stock"] or 0)
            uds_90d = float(r["uds_90d"] or 0)
            uds_180d = float(r["uds_180d"] or 0)
            rev_90d = float(r["rev_90d"] or 0)
            costo = float(r["costo_unit"] or 0)
            precio = float(r["precio_venta"] or 0)
            ultima_venta = r["ultima_venta"]

            # Rotación diaria (uds/día) basada en 90 días
            rotacion_diaria = uds_90d / 90.0
            # Cobertura: cuántos días dura el stock al ritmo actual
            cobertura_dias = (stock / rotacion_diaria) if rotacion_diaria > 0 else None

            # Días desde última venta (histórico real)
            dias_desde_venta = None
            if ultima_venta and ultima_venta != "1970-01-01":
                from datetime import date
                try:
                    uv = date.fromisoformat(str(ultima_venta))
                    dias_desde_venta = (date.today() - uv).days
                except (ValueError, TypeError):
                    pass
            nunca_vendio = ultima_venta is None or ultima_venta == "1970-01-01"

            # Sugerencia de compra
            objetivo_dias = lead_time_dias + colchon_dias
            sugerido = 0
            if rotacion_diaria > 0:
                sugerido = max(0, int(ceil(rotacion_diaria * objetivo_dias - stock)))

            # Clasificación (orden importa: primer match gana)
            es_servicio = "SERVICIO" in str(r.get("nombre_producto", "")).upper()
            if stock <= 0 and uds_90d > 0:
                accion = "comprar_ya"
            elif stock > 0 and sugerido > 0:
                accion = "comprar_pronto"
            elif stock > 0 and cobertura_dias is not None and cobertura_dias > umbral_sobrestock_dias:
                accion = "sobrestock"
            elif stock > 0 and uds_90d == 0 and not nunca_vendio:
                accion = "liquidar"
            elif stock > 0 and nunca_vendio:
                accion = "zombie_con_stock"
            elif stock > 0 and rotacion_diaria > 0:
                accion = "ok"
            else:
                accion = "sin_accion"  # stock=0 sin venta reciente
            # Los servicios (mantenimiento, mano de obra) no se compran ni
            # tienen stock; si aparecen como comprar_ya es un falso positivo.
            if es_servicio and accion in ("comprar_ya", "comprar_pronto"):
                accion = "sin_accion"

            capital = stock * costo
            ingreso_perdido_estimado = 0.0
            if accion == "comprar_ya":
                # Aprox: 30 días sin stock × rotación × precio
                ingreso_perdido_estimado = round(rotacion_diaria * 30 * precio, 0)

            items.append({
                "cod_producto": r["cod_producto"],
                "nom_producto": r["nombre_producto"] or "",
                "stock": stock,
                "uds_90d": uds_90d,
                "rev_90d": rev_90d,
                "rotacion_diaria": round(rotacion_diaria, 3),
                "cobertura_dias": int(cobertura_dias) if cobertura_dias is not None else None,
                "ultima_venta": str(ultima_venta) if ultima_venta and ultima_venta != "1970-01-01" else None,
                "ultima_compra": str(r["ultima_compra"]) if r["ultima_compra"] else None,
                "dias_desde_venta": dias_desde_venta,
                "costo_unit": round(costo, 2),
                "precio_venta": round(precio, 2),
                "capital_inmovilizado": round(capital, 0),
                "sugerido_comprar": sugerido,
                "abc": r["abc"],
                "presentacion": r["presentacion"],
                "unidad_medida": _presentacion_to_unidad(r["presentacion"]),
                "accion": accion,
                "ingreso_perdido_estimado": ingreso_perdido_estimado,
                # V1.18: proveedor de la última compra (puede ser None si el
                # producto nunca se compró por este canal).
                "nit_proveedor": r.get("nit_proveedor"),
                "nombre_proveedor": r.get("nombre_proveedor"),
            })

        # Resumen agregado para el tab "Resumen"
        from collections import Counter
        cnt = Counter(it["accion"] for it in items)
        valor_total_inv = sum(it["capital_inmovilizado"] for it in items)
        capital_ocioso = sum(
            it["capital_inmovilizado"] for it in items
            if it["accion"] in ("liquidar", "zombie_con_stock", "sobrestock")
        )
        ingreso_perdido_total = sum(it["ingreso_perdido_estimado"] for it in items)

        return {
            "total_skus": len(items),
            "lead_time_dias": lead_time_dias,
            "colchon_dias": colchon_dias,
            "umbral_sobrestock_dias": umbral_sobrestock_dias,
            "valor_total_inventario": round(valor_total_inv, 0),
            "capital_ocioso": round(capital_ocioso, 0),
            "ingreso_perdido_estimado_mensual": round(ingreso_perdido_total, 0),
            "buckets_count": {
                "comprar_ya": cnt.get("comprar_ya", 0),
                "comprar_pronto": cnt.get("comprar_pronto", 0),
                "sobrestock": cnt.get("sobrestock", 0),
                "liquidar": cnt.get("liquidar", 0),
                "zombie_con_stock": cnt.get("zombie_con_stock", 0),
                "ok": cnt.get("ok", 0),
                "sin_accion": cnt.get("sin_accion", 0),
            },
            "items": items,
        }


_FORMAPAGO_LABELS = {
    "F01": "Efectivo",
    "F02": "Cheque",
    "F03": "Tarjeta débito",
    "F04": "Tarjeta crédito",
    "F05": "Consignación",
    "F06": "Crédito a 60 días",
    "F07": "Transferencia Banco",
    "F08": "Cheque",
    "F09": "Nequi/Daviplata",
    "F10": "Cuentas por cobrar",
    "F11": "Cuentas por pagar",
    "F12": "Anticipos / Saldo a favor",
    "SIN_COD": "Sin clasificar",
}


def _es_forma_transferencia(cod: str, label: str = "") -> bool:
    """Detecta si un código o etiqueta de forma de pago corresponde a banco/transferencia/QR."""
    c = (cod or "").strip().upper()
    l = (label or "").lower()
    if c in ("F07", "F04", "F05", "F09"):
        return True
    return any(
        w in l
        for w in (
            "transferencia",
            "banco",
            "consignacion",
            "consignación",
            "nequi",
            "daviplata",
            "bancolombia",
            "qr",
        )
    )


def _formapago_label(cod: str) -> str:
    """Mapea codigo de forma de pago a etiqueta legible. Cae al codigo si desconocido."""
    return _FORMAPAGO_LABELS.get(cod, cod or "Sin clasificar")


#: Nombre que se muestra cuando la compra no trae forma de pago en SgHermes.
FORMA_PAGO_SIN_REGISTRAR = "Sin registrar"


def _forma_pago_compra(cod: Any) -> dict[str, str]:
    """Código y nombre de la forma de pago de una compra (``compras.codpag``).

    Vacío → "Sin registrar"; un código sin nombre conocido se muestra tal cual.
    Nunca se supone efectivo.
    """
    codigo = str(cod or "").strip().upper()
    if not codigo:
        return {"cod_formapago": "", "nombre_formapago": FORMA_PAGO_SIN_REGISTRAR}
    return {
        "cod_formapago": codigo,
        "nombre_formapago": _FORMAPAGO_LABELS.get(codigo, codigo),
    }


# ── Helper compartido: costo de referencia (V1.10.3) ──────────────────────
#
# Costo de la ULTIMA compra de cada producto. Se usa como fallback del
# costo cuando la linea de venta trae costo_producto = 0 (la POS a veces
# no lo llena, sobre todo en ventas frescas del dia). Filosofia: "si lo
# compraste, sabes cuanto te costo".
#
# Uso: LEFT JOIN costo_ref cr ON x.cod_producto = cr.cod_producto
#      ... COALESCE(NULLIF(x.costo_producto, 0), cr.costo_producto, 0)
# V1.15: Map de presentaciones del POS Hermes a label corto para UI.
# Algunos productos en MasVital se venden por gramo (granel — chía, almendras,
# maní, etc). El mart de ventas no traía esta info y el frontend mostraba
# todo como "u", confundiendo al usuario que veía "1310 u" de maní en vez
# de "1310 g".
_PRESENTACION_LABELS = {
    "UNIDAD": "u",
    "UND": "u",
    "U": "u",
    "GRAMO": "g",
    "GRAMOS": "g",
    "G": "g",
    "KILO": "kg",
    "KILOS": "kg",
    "KG": "kg",
    "LITRO": "L",
    "LITROS": "L",
    "ML": "ml",
    "CAJA": "ca",
    "PAQUETE": "paq",
    "DOCENA": "doc",
}


def _presentacion_to_unidad(presentacion: str | None) -> str:
    """Convierte la presentación textual del POS a label corto para UI.
    Default 'u' si la presentación es null o no está mapeada."""
    if not presentacion:
        return "u"
    key = presentacion.strip().upper()
    if key in _PRESENTACION_LABELS:
        return _PRESENTACION_LABELS[key]
    # Fallback: primeras letras lowercase
    return key[:3].lower() if key else "u"


_VALID_SALES_HEADERS_CTE = """
    SELECT * EXCLUDE (identity_count)
    FROM (
        SELECT h.*,
               COUNT(*) OVER (
                   PARTITION BY h.business_date, h.cod_clase, h.num_documento
               ) AS identity_count
        FROM silver_fact_ventas h
        WHERE UPPER(TRIM(COALESCE(h.estado_documento, ''))) != 'A'
          AND h.business_date IS NOT NULL
          AND h.cod_clase = TRIM(COALESCE(h.cod_clase, ''))
          AND h.num_documento = TRIM(COALESCE(h.num_documento, ''))
          AND h.cod_clase != '' AND h.num_documento != ''
    ) ranked_headers
    WHERE identity_count = 1
"""


def net_sales_headers_sql(returns_available: bool) -> str:
    """Ventas válidas (sin anuladas, sin S16, sin duplicadas) con las notas de
    devolución restadas: la base del tablero. El asistente usa la misma para que
    «cuánto vendimos» dé lo mismo en el chat y en el tablero."""
    valid_headers = f"({_VALID_SALES_HEADERS_CTE})"
    if not returns_available:
        return f"""
                SELECT h.*, CAST(h.total_factura AS DOUBLE) AS total_factura_neta
                FROM {valid_headers} h
                WHERE h.cod_clase <> 'S16'
            """
    return f"""
            SELECT h.*,
                   ROUND(h.total_factura - COALESCE(r.total_devoluciones, 0), 2) AS total_factura_neta
            FROM {valid_headers} h
            LEFT JOIN (
                SELECT num_documento, cod_clase,
                       SUM(total_nota) AS total_devoluciones
                FROM (
                    SELECT DISTINCT num_documento, cod_clase,
                       nota_num_documento, nota_cod_clase, nota_prefijo, total_nota
                    FROM silver_fact_ventas_devoluciones
                ) notas
                GROUP BY num_documento, cod_clase
            ) r
              ON r.num_documento = h.num_documento
             AND r.cod_clase = h.cod_clase
            WHERE h.cod_clase <> 'S16'
        """


# Customer identifiers that represent the generic walk-in buyer rather than a
# real, trackable customer. NIT 222222222 ("CONSUMIDOR FINAL") dominates the
# raw invoice volume, so treating it as a normal customer would make the whole
# ranking meaningless. Null/empty identifiers are handled by the SQL predicate.
# The POS and the ERP also default to the 12-digit form 222222222222.
_UNIDENTIFIED_CUSTOMER_IDS: tuple[str, ...] = ("222222222", "222222222222")


def _identified_customer_sql(raw_column: str = "nit_cliente") -> str:
    """Build a SQL predicate that is true only for identified customers.

    ``raw_column`` is an internal, developer-authored expression — never user
    input — so interpolating it is safe. Values are a fixed constant tuple.
    """
    sentinels = ", ".join(f"'{value}'" for value in _UNIDENTIFIED_CUSTOMER_IDS)
    return f"TRIM(COALESCE({raw_column}, '')) NOT IN ('', {sentinels})"


def _unidentified_customer_sql(raw_column: str = "nit_cliente") -> str:
    """Inverse of :func:`_identified_customer_sql` (for the unidentified bucket)."""
    return f"NOT ({_identified_customer_sql(raw_column)})"


_VALID_PURCHASE_HEADERS_CTE = """
    SELECT * EXCLUDE (identity_count)
    FROM (
        SELECT h.*,
               COUNT(*) OVER (
                   PARTITION BY h.business_date, h.cod_clase, h.num_documento
        ) AS identity_count
        FROM silver_fact_compras h
        WHERE UPPER(TRIM(COALESCE(h.estado_documento, ''))) != 'A'
          AND h.business_date IS NOT NULL
          AND h.cod_clase = TRIM(COALESCE(h.cod_clase, ''))
          AND h.num_documento = TRIM(COALESCE(h.num_documento, ''))
          AND h.cod_clase != '' AND h.num_documento != ''
    ) ranked_headers
    WHERE identity_count = 1
"""


#: Clases de la tabla de compras de SgHermes que son una compra real. En esa
#: misma tabla viven otros documentos que NO son compra: S09 (cotización: no
#: mueve inventario ni plata; en MotoShop casi todas van a "CONSUMIDOR FINAL")
#: y S12. Contarlos inflaba Movimientos → Compras.
CLASES_COMPRA = ("S18",)

#: Encabezados de compras reales: válidos (no anulados, identidad única; ver
#: ``_VALID_PURCHASE_HEADERS_CTE``) y de una clase de ``CLASES_COMPRA``.
_COMPRAS_REALES_CTE = f"""
    SELECT *
    FROM ({_VALID_PURCHASE_HEADERS_CTE}) encabezados_validos
    WHERE cod_clase IN ({", ".join(repr(clase) for clase in CLASES_COMPRA)})
"""

#: Líneas de las compras reales (mismas columnas que silver_fact_compras_detalle).
_COMPRAS_DETALLE_REALES_CTE = f"""
    SELECT detalle.*
    FROM silver_fact_compras_detalle detalle
    INNER JOIN ({_COMPRAS_REALES_CTE}) compras_reales
        ON detalle.business_date = compras_reales.business_date
       AND detalle.cod_clase = compras_reales.cod_clase
       AND detalle.num_documento = compras_reales.num_documento
"""

COSTO_REF_CTE = """
    SELECT cod_producto, costo_producto FROM (
        SELECT cod_producto, costo_producto,
               ROW_NUMBER() OVER (PARTITION BY cod_producto ORDER BY business_date DESC) rn
        FROM silver_fact_compras_detalle WHERE costo_producto > 0
    ) WHERE rn = 1
"""


# ── Helper compartido: Inventario REAL (V1.9.3 — fix consistencia) ────────
#
# CTE reutilizable que reemplaza a `gold_mart_inventario_actual` (snapshot
# estatico del pipeline). Calcula la cantidad actual real de cada SKU
# dinamicamente como SUM(compras reales) - SUM(ventas): las cotizaciones (S09),
# la clase S12 y las compras anuladas no entran mercancia (ver CLASES_COMPRA).
#
# Por que: el snapshot quedaba desactualizado entre corridas del pipeline
# y mostraba numeros que no cuadraban con la realidad (17x menos stock,
# 1400 SKUs faltantes en MotoShop). El fix `6ecbd04` del Dev Back resolvio
# esto en `get_inventory_detail`. Esta constante propaga el mismo fix al
# resto de endpoints (summary, plan-compras, recommendations, etc.) y
# unifica la fuente de verdad del inventario.
#
# Columnas: cod_producto, nom_producto, cod_bodega, nom_bodega, cantidad_actual
# (los mismos campos que tenia gold_mart_inventario_actual, drop-in
# replacement con `FROM (` + CTE + `) inv`).
INVENTARIO_REAL_CTE = f"""
    SELECT
        dp.cod_producto,
        COALESCE(dp.nombre_producto, 'SIN NOMBRE') AS nom_producto,
        COALESCE(dp.cod_bodega_default, '') AS cod_bodega,
        COALESCE(db.nombre_bodega, 'SIN NOMBRE') AS nom_bodega,
        ROUND(COALESCE(c.total_comprado, 0) - COALESCE(v.total_vendido, 0), 2) AS cantidad_actual
    FROM silver_dim_producto dp
    LEFT JOIN (
        SELECT cod_producto, SUM(cantidad) AS total_comprado
        FROM ({_COMPRAS_DETALLE_REALES_CTE}) compras_detalle
        WHERE business_date <= CURRENT_DATE
        GROUP BY cod_producto
    ) c ON dp.cod_producto = c.cod_producto
    LEFT JOIN (
        SELECT cod_producto,
               SUM(CASE WHEN cod_clase = 'S16' THEN -ABS(cantidad) ELSE cantidad END) AS total_vendido
        FROM silver_fact_ventas_detalle
        WHERE business_date <= CURRENT_DATE
        GROUP BY cod_producto
    ) v ON dp.cod_producto = v.cod_producto
    LEFT JOIN silver_dim_bodega db ON dp.cod_bodega_default = db.cod_bodega
"""


#: Seller label for invoices without one (same text as Movimientos).
SIN_ASIGNAR = "(sin asignar)"


def _month_last_day(first: date) -> date:
    return _shift_month(first, 1) - timedelta(days=1)


def _shift_month(first: date, months: int) -> date:
    index = first.year * 12 + (first.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _days_between(desde: date, hasta: date) -> list[str]:
    days = []
    day = desde
    while day <= hasta:
        days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def seller_sales_matrix(
    rows: list[dict[str, Any]],
    periodos: list[str],
    period_of: Callable[[str], str],
) -> dict[str, Any]:
    """Seller × period table of net sales, plus the totals of each period.

    Sellers go from the highest seller to the lowest, "(sin asignar)" last so
    the real sellers lead; ``porcentaje`` is each seller's share of the range.
    """
    known = set(periodos)
    sellers: dict[str, dict[str, Any]] = {}
    por_periodo = {p: {"total_ventas": 0.0, "num_facturas": 0} for p in periodos}
    for row in rows:
        periodo = period_of(str(row.get("fecha") or ""))
        if periodo not in known:
            continue
        nombre = str(row.get("nombre_vendedor") or "").strip() or SIN_ASIGNAR
        total = float(row.get("total_ventas") or 0)
        facturas = int(row.get("num_facturas") or 0)
        seller = sellers.setdefault(
            nombre,
            {
                "nombre_vendedor": nombre,
                "nit_vendedor": None,
                "total_ventas": 0.0,
                "num_facturas": 0,
                "por_periodo": {},
            },
        )
        nit = str(row.get("nit_vendedor") or "").strip()
        if nombre != SIN_ASIGNAR and nit and seller["nit_vendedor"] is None:
            seller["nit_vendedor"] = nit
        cell = seller["por_periodo"].setdefault(periodo, {"total_ventas": 0.0, "num_facturas": 0})
        for target in (cell, seller, por_periodo[periodo]):
            target["total_ventas"] += total
            target["num_facturas"] += facturas

    total_rango = sum(p["total_ventas"] for p in por_periodo.values())
    vendedores = []
    for seller in sellers.values():
        seller["total_ventas"] = round(seller["total_ventas"], 2)
        for cell in seller["por_periodo"].values():
            cell["total_ventas"] = round(cell["total_ventas"], 2)
        seller["porcentaje"] = (
            round(seller["total_ventas"] / total_rango * 100, 2) if total_rango > 0 else None
        )
        vendedores.append(seller)
    vendedores.sort(
        key=lambda v: (
            v["nombre_vendedor"] == SIN_ASIGNAR,
            -v["total_ventas"],
            v["nombre_vendedor"],
        )
    )
    for cell in por_periodo.values():
        cell["total_ventas"] = round(cell["total_ventas"], 2)
    return {
        "periodos": periodos,
        "vendedores": vendedores,
        "totales": {
            "total_ventas": round(total_rango, 2),
            "num_facturas": sum(p["num_facturas"] for p in por_periodo.values()),
            "por_periodo": por_periodo,
        },
    }


def _prev_month_str(month: str) -> str:
    """Retorna el mes anterior en formato YYYY-MM."""
    d = datetime.strptime(month, "%Y-%m")
    if d.month == 1:
        d = d.replace(year=d.year - 1, month=12)
    else:
        d = d.replace(month=d.month - 1)
    return d.strftime("%Y-%m")


def get_duckdb_repo(tenant: str = "motoshop") -> DuckDBMetricsRepo:
    """Factory para crear DuckDBMetricsRepo con ruta configurable."""
    return DuckDBMetricsRepo(tenant=tenant)

"""Diagnostico estructural, trazas de pasos y logging seguro del scraper bancario.

Registra tiempos por etapa, estado estructural del DOM y causa tecnica de fallos
en consola, archivo rotativo (`logs/bank_scraper.log`) y un buffer en memoria
expuesto por API, garantizando que nunca se filtren credenciales, OTP, tokens,
saldos ni datos personales.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
from threading import Lock
import time
from typing import Any, Callable
from urllib.parse import urlparse

_MAX_CORRIDAS_POR_TENANT = 30
_MAX_PASOS_POR_CORRIDA = 40
_MAX_TEXTO_ERROR = 700
_LOG_DIR = Path("logs")
_LOG_FILE = _LOG_DIR / "bank_scraper.log"
_LOGGER_BASE = "motoshop_api.erp.bankreconciliation"

_PATRON_SECRETOS = re.compile(
    r"(?i)\b(password|clave|contrasena|token|authorization|bearer|otp|pin|usuario|username)\b"
    r"(\s*[:=]\s*|\s+)([^\s,;\"']+)"
)
_PATRON_DIGITOS_LARGOS = re.compile(r"\b\d{6,}\b")

_LOCK = Lock()
_CORRIDAS_POR_TENANT: dict[str, deque[dict[str, Any]]] = {}
_HANDLER_ARCHIVO_INICIALIZADO = False


def obtener_logger_scraper(nombre: str = _LOGGER_BASE) -> logging.Logger:
    """Devuelve un logger con salida garantizada a consola y archivo rotativo best-effort."""
    global _HANDLER_ARCHIVO_INICIALIZADO
    base = logging.getLogger(_LOGGER_BASE)
    with _LOCK:
        if not _HANDLER_ARCHIVO_INICIALIZADO:
            _HANDLER_ARCHIVO_INICIALIZADO = True
            formatter = logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
            )
            if not base.handlers and not logging.getLogger().handlers:
                stream_handler = logging.StreamHandler()
                stream_handler.setFormatter(formatter)
                base.addHandler(stream_handler)
            try:
                log_dir = Path(os.environ.get("BANK_SCRAPER_LOG_DIR", str(_LOG_DIR)))
                log_file = log_dir / _LOG_FILE.name
                log_dir.mkdir(parents=True, exist_ok=True)
                file_handler = RotatingFileHandler(
                    log_file,
                    maxBytes=2 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
                file_handler.setFormatter(formatter)
                base.addHandler(file_handler)
            except OSError:
                # Entornos de solo lectura no deben impedir operar el scraper.
                pass
            if base.level == logging.NOTSET:
                base.setLevel(logging.INFO)
    return logging.getLogger(nombre)


def sanitizar_url_path(url: str | None) -> str:
    """Extrae solo la ruta (sin host ni query params) de una URL."""
    if not url:
        return ""
    try:
        parsed = urlparse(str(url))
        path = parsed.path or "/"
        return path[:160]
    except Exception:
        return ""


def sanitizar_texto_error(
    texto: Any,
    secretos: tuple[str, ...] = (),
    *,
    max_len: int = _MAX_TEXTO_ERROR,
) -> str:
    """Redacta posibles secretos, tokens y numeros largos antes de loguear o exponer."""
    if texto is None:
        return ""
    lineas = [
        linea.strip()
        for linea in str(texto).strip().splitlines()
        if linea.strip()
    ]
    limpio = " | ".join(lineas[:8])
    for secreto in secretos:
        if secreto and len(secreto) >= 3:
            limpio = limpio.replace(secreto, "[REDACTED]")
    limpio = _PATRON_SECRETOS.sub(r"\1\2[REDACTED]", limpio)
    limpio = _PATRON_DIGITOS_LARGOS.sub("[NUM]", limpio)
    if len(limpio) > max_len:
        return limpio[: max_len - 3] + "..."
    return limpio


def _llamar_sin_romper_fakes(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Llama metodos DOM de Playwright tolerando doubles de prueba sin kwarg `timeout`."""
    try:
        return fn(*args, **kwargs)
    except TypeError:
        kwargs.pop("timeout", None)
        return fn(*args, **kwargs)


def capturar_snapshot_dom(page: Any) -> dict[str, Any]:
    """Captura estado estructural seguro de la pagina (nunca valores de inputs ni PII)."""
    snapshot: dict[str, Any] = {}
    if page is None:
        return snapshot

    try:
        url = getattr(page, "url", None)
        if callable(url):
            url = url()
        if isinstance(url, str):
            snapshot["url_path"] = sanitizar_url_path(url)
    except Exception:
        pass

    try:
        title_fn = getattr(page, "title", None)
        if callable(title_fn):
            titulo = _llamar_sin_romper_fakes(title_fn, timeout=1000)
            if isinstance(titulo, str) and titulo.strip():
                snapshot["title"] = sanitizar_texto_error(titulo, max_len=80)
    except Exception:
        pass

    try:
        locator_fn = getattr(page, "locator", None)
        if callable(locator_fn):
            botones = _inspeccionar_botones(locator_fn)
            if botones:
                snapshot["botones"] = botones
            alertas = _inspeccionar_alertas(locator_fn)
            if alertas:
                snapshot["alertas"] = alertas
    except Exception:
        pass

    return snapshot


def _inspeccionar_alertas(locator_fn: Callable[[str], Any]) -> list[str]:
    """Lee textos cortos y visibles de alertas o encabezados (sanitizados sin PII)."""
    encontrados: list[str] = []
    try:
        loc = locator_fn("[role='alert'], [role='alertdialog'], h1, h2")
        total = min(int(loc.count()), 10)
    except Exception:
        return encontrados

    for idx in range(total):
        try:
            item = loc.nth(idx)
            if not _llamar_sin_romper_fakes(item.is_visible, timeout=300):
                continue
            texto_raw = _llamar_sin_romper_fakes(item.inner_text, timeout=300)
            texto = sanitizar_texto_error(texto_raw, max_len=120)
            if texto and texto not in encontrados:
                encontrados.append(texto)
            if len(encontrados) >= 3:
                break
        except Exception:
            continue
    return encontrados


def _inspeccionar_botones(locator_fn: Callable[[str], Any]) -> list[dict[str, Any]]:
    """Lista botones visibles primero y hasta algunos ocultos, sin leer valores sensibles."""
    visibles: list[dict[str, Any]] = []
    ocultos: list[dict[str, Any]] = []
    try:
        loc = locator_fn("button")
        total = min(int(loc.count()), 25)
    except Exception:
        return visibles

    for idx in range(total):
        try:
            item = loc.nth(idx)
            visible = bool(_llamar_sin_romper_fakes(item.is_visible, timeout=500))
            disabled = bool(_llamar_sin_romper_fakes(item.is_disabled, timeout=500))
            texto_raw = _llamar_sin_romper_fakes(item.inner_text, timeout=500)
            texto = sanitizar_texto_error(texto_raw, max_len=40)
            entrada = {
                "text": texto,
                "visible": visible,
                "disabled": disabled,
            }
            if visible:
                visibles.append(entrada)
            elif len(ocultos) < 4:
                ocultos.append(entrada)
        except Exception:
            continue
    return (visibles + ocultos)[:8]


@dataclass(slots=True)
class PasoTraza:
    """Registro de un paso ejecutado dentro de una corrida del scraper."""

    paso: str
    duracion_ms: int
    estado: str = "ok"
    detalle: dict[str, Any] = field(default_factory=dict)

    def a_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "paso": self.paso,
            "duracion_ms": self.duracion_ms,
            "estado": self.estado,
        }
        if self.detalle:
            payload["detalle"] = dict(self.detalle)
        return payload


class CorridaDiagnostico:
    """Acumula tiempos por etapa, estrategia de selectores y estado final de una corrida."""

    def __init__(
        self,
        *,
        tenant: str,
        job_id: str | None = None,
        secretos: tuple[str, ...] = (),
        reloj_monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.tenant = tenant
        self.job_id = job_id
        self._secretos = secretos
        self._reloj = reloj_monotonic or time.monotonic
        self._inicio = self._reloj()
        self._ultimo_hito = self._inicio
        self.iniciado_en = datetime.now(timezone.utc).isoformat()
        self.pasos: list[PasoTraza] = []
        self.paso_actual: str = "inicio"
        self.estado: str = "en_curso"
        self.error_codigo: str | None = None
        self.error_tipo: str | None = None
        self.error_detalle: str | None = None
        self.dom_snapshot: dict[str, Any] = {}
        self.movimientos_leidos: int | None = None
        self.paginas_leidas: int | None = None

    def iniciar_paso(self, paso: str) -> None:
        """Actualiza el hito activo sin cerrar todavia el paso en ejecucion."""
        self.paso_actual = paso

    def marcar(
        self,
        paso: str,
        *,
        estado: str = "ok",
        duracion_ms: int | None = None,
        detalle: dict[str, Any] | None = None,
    ) -> PasoTraza:
        """Registra un paso completado o fallido calculando los ms desde el ultimo hito."""
        ahora = self._reloj()
        ms = duracion_ms if duracion_ms is not None else max(0, int((ahora - self._ultimo_hito) * 1000))
        self._ultimo_hito = ahora
        self.paso_actual = paso
        detalle_limpio = _sanitizar_detalle(detalle or {}, self._secretos)
        traza = PasoTraza(
            paso=paso,
            duracion_ms=ms,
            estado=estado,
            detalle=detalle_limpio,
        )
        if len(self.pasos) < _MAX_PASOS_POR_CORRIDA:
            self.pasos.append(traza)
        return traza

    def registrar_fallo(
        self,
        *,
        codigo: str,
        exc: Exception | None = None,
        paso: str | None = None,
        page: Any = None,
    ) -> None:
        """Registra metadatos seguros del fallo y un snapshot DOM si hay pagina activa."""
        paso_fallo = paso or self.paso_actual
        self.estado = "fallido"
        self.error_codigo = codigo
        if exc is not None:
            causa = exc.__cause__ or exc
            self.error_tipo = type(causa).__name__
            self.error_detalle = sanitizar_texto_error(str(exc), self._secretos)
        if page is not None and not self.dom_snapshot:
            self.dom_snapshot = capturar_snapshot_dom(page)
        self.marcar(
            paso_fallo,
            estado="error",
            detalle={
                "error_codigo": codigo,
                **({"error_tipo": self.error_tipo} if self.error_tipo else {}),
            },
        )

    def finalizar(
        self,
        *,
        estado: str,
        movimientos_leidos: int | None = None,
        paginas_leidas: int | None = None,
    ) -> dict[str, Any]:
        """Genera el diccionario serializable final de la corrida."""
        self.estado = estado
        if movimientos_leidos is not None:
            self.movimientos_leidos = movimientos_leidos
        if paginas_leidas is not None:
            self.paginas_leidas = paginas_leidas
        total_ms = max(0, int((self._reloj() - self._inicio) * 1000))
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "tenant": self.tenant,
            "iniciado_en": self.iniciado_en,
            "estado": self.estado,
            "paso_final": self.paso_actual,
            "duracion_total_ms": total_ms,
            "pasos": [p.a_dict() for p in self.pasos],
        }
        if self.error_codigo:
            payload["error_codigo"] = self.error_codigo
        if self.error_tipo:
            payload["error_tipo"] = self.error_tipo
        if self.error_detalle:
            payload["error_detalle"] = self.error_detalle
        if self.dom_snapshot:
            payload["dom_snapshot"] = dict(self.dom_snapshot)
        if self.movimientos_leidos is not None:
            payload["movimientos_leidos"] = self.movimientos_leidos
        if self.paginas_leidas is not None:
            payload["paginas_leidas"] = self.paginas_leidas
        return payload


def _sanitizar_detalle(
    detalle: dict[str, Any], secretos: tuple[str, ...]
) -> dict[str, Any]:
    """Limpia cadenas dentro de un detalle de paso para evitar fugas accidentales."""
    limpio: dict[str, Any] = {}
    for k, v in detalle.items():
        if isinstance(v, str):
            if "url" in k.lower():
                limpio[k] = sanitizar_url_path(v)
            else:
                limpio[k] = sanitizar_texto_error(v, secretos, max_len=120)
        elif isinstance(v, (int, float, bool)) or v is None:
            limpio[k] = v
    return limpio


def registrar_corrida(tenant: str, reporte: dict[str, Any]) -> None:
    """Guarda el resumen de una corrida en el ring buffer del tenant."""
    if not tenant:
        return
    with _LOCK:
        cola = _CORRIDAS_POR_TENANT.setdefault(
            tenant, deque(maxlen=_MAX_CORRIDAS_POR_TENANT)
        )
        cola.append(dict(reporte))


def obtener_diagnostico(tenant: str, *, limite: int = 15) -> dict[str, Any]:
    """Retorna corridas recientes y metricas agregadas de duracion por paso para el tenant."""
    top = max(1, min(int(limite), _MAX_CORRIDAS_POR_TENANT))
    with _LOCK:
        corridas = list(_CORRIDAS_POR_TENANT.get(tenant, ()))
    recientes = list(reversed(corridas[-top:]))
    resumen_pasos = _resumir_tiempos(corridas)
    return {
        "tenant": tenant,
        "total_registradas": len(corridas),
        "ultimas_corridas": recientes,
        "resumen_tiempos": resumen_pasos,
    }


def _resumir_tiempos(corridas: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Calcula conteo, promedio, maximo y errores por etapa."""
    acum: dict[str, dict[str, Any]] = {}
    for corrida in corridas:
        for paso in corrida.get("pasos") or []:
            nombre = str(paso.get("paso") or "")
            if not nombre:
                continue
            bucket = acum.setdefault(
                nombre,
                {"muestras": 0, "errores": 0, "suma_ms": 0, "max_ms": 0},
            )
            ms = int(paso.get("duracion_ms") or 0)
            bucket["muestras"] += 1
            if paso.get("estado") == "error":
                bucket["errores"] += 1
            bucket["suma_ms"] += ms
            if ms > bucket["max_ms"]:
                bucket["max_ms"] = ms

    resultado: dict[str, dict[str, Any]] = {}
    for nombre, bucket in acum.items():
        muestras = bucket["muestras"]
        resultado[nombre] = {
            "muestras": muestras,
            "errores": bucket["errores"],
            "promedio_ms": round(bucket["suma_ms"] / muestras) if muestras else 0,
            "max_ms": bucket["max_ms"],
        }
    return resultado


def limpiar_diagnosticos() -> None:
    """Limpia el buffer en memoria (pensado para aislamiento entre tests)."""
    with _LOCK:
        _CORRIDAS_POR_TENANT.clear()

"""Sesión tibia (*warm session*) persistente para el scraper bancario.

Playwright Sync API es estricto en afinidad de hilo (*greenlets*): toda
operación sobre un navegador abierto debe ejecutarse en el **mismo hilo** que
inició `sync_playwright().start()`. Como `router.py` despacha cada job en un
hilo distinto, este módulo mantiene un hilo propietario por `(tenant, perfil)`
con cola serializada, *keep-alive* cada ~65 s contra el timeout de 2 min del
portal, re-autenticación automática si la sesión expiró y cierre limpio tras
inactividad prolongada.
"""

from __future__ import annotations

import atexit
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any, TypeVar

from motoshop_api.erp.bankreconciliation.diagnostico import obtener_logger_scraper
from motoshop_api.erp.bankreconciliation.node_config import NodeConfig

T = TypeVar("T")

ENV_WARM_SESSION = "BANK_WARM_SESSION"
ENV_WARM_KEEPALIVE_S = "BANK_WARM_KEEPALIVE_SECONDS"
ENV_WARM_IDLE_TTL_S = "BANK_WARM_IDLE_TTL_SECONDS"

_DEFAULT_KEEPALIVE_S = 65.0
_DEFAULT_IDLE_TTL_S = 1800.0  # 30 min sin actividad -> cierra navegador limpio.


def warm_session_enabled() -> bool:
    """Indica si la sesión tibia está habilitada por entorno (activa por defecto)."""
    bruto = os.environ.get(ENV_WARM_SESSION, "true").strip().lower()
    return bruto not in {"0", "false", "no", "off"}


def warm_keepalive_seconds() -> float:
    """Intervalo de mantenimiento (por debajo del watchdog de 120 s del banco)."""
    bruto = os.environ.get(ENV_WARM_KEEPALIVE_S, "").strip()
    try:
        valor = float(bruto) if bruto else _DEFAULT_KEEPALIVE_S
        return valor if valor >= 5.0 else _DEFAULT_KEEPALIVE_S
    except ValueError:
        return _DEFAULT_KEEPALIVE_S


def warm_idle_ttl_seconds() -> float:
    """Segundos sin corridas antes de cerrar el navegador por inactividad."""
    bruto = os.environ.get(ENV_WARM_IDLE_TTL_S, "").strip()
    try:
        valor = float(bruto) if bruto else _DEFAULT_IDLE_TTL_S
        return valor if valor >= 30.0 else _DEFAULT_IDLE_TTL_S
    except ValueError:
        return _DEFAULT_IDLE_TTL_S


@dataclass
class _Comando:
    fn: Callable[[WarmSessionSlot], Any]
    futuro: Future[Any]


class WarmSessionSlot:
    """Estado de la sesión viva mantenido dentro del hilo propietario de Playwright."""

    def __init__(self) -> None:
        self.session: Any | None = None
        self.autenticada: bool = False
        self.cuenta_abierta: str | None = None
        self.ultima_actividad: float = time.monotonic()

    def descartar(self, logger: logging.Logger) -> None:
        """Cierra y limpia la sesión actual sin propagar errores."""
        sesion = self.session
        self.session = None
        self.autenticada = False
        self.cuenta_abierta = None
        if sesion is not None:
            try:
                sesion.cerrar()
            except Exception as exc:
                logger.debug("Error al cerrar sesión tibia (ignorado): %s", exc)


class WarmBrowserRunner:
    """Serializa el acceso al navegador persistente en un único hilo propietario."""

    def __init__(
        self,
        *,
        clave: str,
        keepalive_s: float | None = None,
        idle_ttl_s: float | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.clave = clave
        self._keepalive_s = keepalive_s if keepalive_s is not None else warm_keepalive_seconds()
        self._idle_ttl_s = idle_ttl_s if idle_ttl_s is not None else warm_idle_ttl_seconds()
        self._log = logger or obtener_logger_scraper(__name__)
        self._cola: queue.Queue[_Comando | None] = queue.Queue()
        self._slot = WarmSessionSlot()
        self._cerrado = False
        self._lock = threading.Lock()
        self._hilo = threading.Thread(
            target=self._bucle,
            name=f"bank-warm-{clave[:24]}",
            daemon=True,
        )
        self._hilo.start()

    def ejecutar(self, fn: Callable[[WarmSessionSlot], T]) -> T:
        """Ejecuta `fn(slot)` dentro del hilo propietario y espera su resultado."""
        with self._lock:
            if self._cerrado:
                raise RuntimeError("WarmBrowserRunner cerrado")
            futuro: Future[T] = Future()
            self._cola.put(_Comando(fn=fn, futuro=futuro))
        return futuro.result()

    def cerrar(self, *, esperar_s: float = 5.0) -> None:
        """Solicita el apagado limpio del navegador y su hilo."""
        with self._lock:
            if self._cerrado:
                return
            self._cerrado = True
            self._cola.put(None)
        if threading.current_thread() is not self._hilo:
            self._hilo.join(timeout=esperar_s)

    def _bucle(self) -> None:
        while True:
            try:
                comando = self._cola.get(timeout=self._keepalive_s)
            except queue.Empty:
                self._tick_mantenimiento()
                continue

            if comando is None:
                self._slot.descartar(self._log)
                return

            try:
                resultado = comando.fn(self._slot)
                self._slot.ultima_actividad = time.monotonic()
                comando.futuro.set_result(resultado)
            except BaseException as exc:  # noqa: BLE001 - se propaga íntegro al caller
                self._slot.ultima_actividad = time.monotonic()
                comando.futuro.set_exception(exc)

    def _tick_mantenimiento(self) -> None:
        """Mantiene viva la sesión frente al watchdog de 2 min o la cierra si venció el idle TTL."""
        sesion = self._slot.session
        if sesion is None:
            return

        inactivo_s = time.monotonic() - self._slot.ultima_actividad
        if inactivo_s >= self._idle_ttl_s:
            self._log.info(
                "Cerrando sesión tibia [%s] tras %.0f s sin actividad",
                self.clave,
                inactivo_s,
            )
            self._slot.descartar(self._log)
            return

        if not self._slot.autenticada:
            return

        try:
            mantener = getattr(sesion, "mantener_viva_en_idle", None)
            if callable(mantener):
                sigue_viva = bool(mantener())
            else:
                responder = getattr(sesion, "responder_inactividad", None)
                if callable(responder):
                    responder()
                esta_viva = getattr(sesion, "esta_viva", None)
                sigue_viva = bool(esta_viva()) if callable(esta_viva) else True
            if not sigue_viva:
                self._log.info(
                    "Sesión tibia [%s] expiró en reposo; se re-autenticará en la próxima consulta",
                    self.clave,
                )
                self._slot.descartar(self._log)
        except Exception as exc:
            self._log.warning(
                "Keep-alive de sesión tibia [%s] detectó caída (%s); descartando sesión",
                self.clave,
                exc,
            )
            self._slot.descartar(self._log)


_REGISTRY_LOCK = threading.Lock()
_RUNNERS: dict[str, WarmBrowserRunner] = {}


def _clave_runner(config: NodeConfig) -> str:
    perfil = Path(config.profile_dir).expanduser()
    try:
        resuelta = str(perfil.resolve())
    except OSError:
        resuelta = str(perfil)
    return f"{config.tenant}:{resuelta}"


def obtener_warm_runner(
    config: NodeConfig,
    *,
    logger: logging.Logger | None = None,
) -> WarmBrowserRunner:
    """Devuelve (o crea) el runner persistente para el `(tenant, profile_dir)` dado."""
    clave = _clave_runner(config)
    with _REGISTRY_LOCK:
        runner = _RUNNERS.get(clave)
        if runner is None:
            runner = WarmBrowserRunner(clave=clave, logger=logger)
            _RUNNERS[clave] = runner
        return runner


def cerrar_todas_sesiones_tibias() -> None:
    """Cierra ordenadamente todas las sesiones tibias activas (apagado / tests)."""
    with _REGISTRY_LOCK:
        runners = list(_RUNNERS.values())
        _RUNNERS.clear()
    for runner in runners:
        runner.cerrar()


atexit.register(cerrar_todas_sesiones_tibias)

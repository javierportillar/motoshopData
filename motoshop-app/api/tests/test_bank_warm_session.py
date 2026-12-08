"""Tests de sesión tibia persistente, afinidad de hilo y auto-relogin."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from motoshop_api.erp.bankreconciliation.node_config import NodeConfig, load_node_config
from motoshop_api.erp.bankreconciliation.scraper import (
    CODIGO_CREDENCIAL_INVALIDA,
    CODIGO_SESION_EXPIRADA,
    BankScrapeError,
    BankScraper,
)
from motoshop_api.erp.bankreconciliation.vault import Entry
from motoshop_api.erp.bankreconciliation.warm_session import (
    WarmBrowserRunner,
    cerrar_todas_sesiones_tibias,
)


@pytest.fixture(autouse=True)
def _cerrar_runners():
    cerrar_todas_sesiones_tibias()
    yield
    cerrar_todas_sesiones_tibias()


class _VaultPrueba:
    def get_entry(self, _name: str) -> Entry:
        return Entry(
            username="usuario_prueba",
            password="clave_prueba",
            updated_at=datetime(2026, 12, 7, 10, 0),
        )


def _config(tmp_path: Path, tenant: str = "masvital") -> NodeConfig:
    perfil = tmp_path / f"perfil_{tenant}"
    perfil.mkdir(parents=True, exist_ok=True)
    return load_node_config(
        {
            "BANK_SCRAPER_ENABLED": "true",
            "BANK_TENANT": tenant,
            "BANK_ACCOUNT_LABEL": "MasVital",
            "BANK_CREDENTIAL_ENTRY": f"bancolombia-{tenant}",
            "BANK_PROFILE_DIR": str(perfil),
            "BANK_WINDOW_START": "2026-10-21",
            "BANK_WINDOW_END": "2026-10-21",
        }
    )


class _EstadoCompartido:
    def __init__(self) -> None:
        self.hilos: list[int] = []
        self.aperturas = 0
        self.logins = 0
        self.cierres = 0
        self.volver_home_llamadas = 0
        self.mantener_llamadas = 0
        self.expirar_en_siguiente_lectura = False
        self.forzar_viva = True
        self.forzar_volver_home = True


class _SesionTibiaFalsa:
    def __init__(self, estado: _EstadoCompartido) -> None:
        self._estado = estado
        self._url = "https://svpersonas.apps.bancolombia.com/autenticacion"
        self._autenticado = False
        self._estado.aperturas += 1
        self._estado.hilos.append(threading.get_ident())

    def ir_a_autenticacion(self) -> None:
        self._estado.hilos.append(threading.get_ident())
        self._url = "https://svpersonas.apps.bancolombia.com/autenticacion"

    def escribir_credenciales(self, _u: str, _c: str) -> None:
        self._estado.hilos.append(threading.get_ident())
        self._estado.logins += 1

    def enviar_login(self) -> None:
        self._estado.hilos.append(threading.get_ident())
        self._autenticado = True
        self._url = "https://svpersonas.apps.bancolombia.com/home"

    def enviar_formulario(self) -> None:
        self.enviar_login()

    def hay_codigo_otp(self) -> bool:
        return False

    def escribir_codigo_otp(self, _codigo: str) -> None:
        pass

    def ir_a_home(self) -> None:
        self._estado.hilos.append(threading.get_ident())
        self._url = "https://svpersonas.apps.bancolombia.com/home"

    def ir_a_movimientos(self) -> None:
        self._estado.hilos.append(threading.get_ident())
        self._url = "https://svpersonas.apps.bancolombia.com/detalles-y-movimientos/cuentas"

    def url_actual(self) -> str:
        return self._url

    def texto_visible(self) -> str:
        return "Tus productos" if self._autenticado else "Iniciar sesión"

    def tarjetas_de_cuenta(self) -> list[str]:
        if self._estado.expirar_en_siguiente_lectura:
            self._estado.expirar_en_siguiente_lectura = False
            raise BankScrapeError(CODIGO_SESION_EXPIRADA, "sesión caducada en portal")
        return ["MasVital"]

    def abrir_cuenta(self, _etiqueta: str) -> None:
        pass

    def filas_de_movimientos(self) -> list[list[str]]:
        return [
            ["21 oct 2026", "21 oct 2026", "PAGO QR JUAN PEREZ", "0092055984", "$ 40.000,00"],
        ]

    def hay_pagina_siguiente(self) -> bool:
        return False

    def ir_a_pagina_siguiente(self) -> None:
        pass

    def responder_inactividad(self) -> bool:
        return False

    def resolver_conflicto_sesion(self) -> bool:
        return False

    def esta_viva(self) -> bool:
        return self._estado.forzar_viva

    def sesion_autenticada_aparente(self, _path_auth: str = "/autenticacion") -> bool:
        return self._estado.forzar_viva and self._autenticado

    def volver_a_home_spa(self, _path_home: str = "/home") -> bool:
        self._estado.volver_home_llamadas += 1
        if not self._estado.forzar_volver_home:
            return False
        self._url = "https://svpersonas.apps.bancolombia.com/home"
        return True

    def mantener_viva_en_idle(self) -> bool:
        self._estado.mantener_llamadas += 1
        return self._estado.forzar_viva

    def cerrar(self) -> None:
        self._estado.cierres += 1


def test_sesion_tibia_reutiliza_mismo_hilo_y_evita_relogin(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]

    scraper = BankScraper(
        session_factory=lambda _cfg: _SesionTibiaFalsa(estado),
        vault=_VaultPrueba(),
        reloj=lambda: ahora[0],
        warm_session=True,
    )

    res1 = scraper.scrape(config)
    assert len(res1.movimientos) == 1
    assert estado.aperturas == 1
    assert estado.logins == 1
    assert estado.cierres == 0

    # Avanzar reloj > 30 s para cumplir intervalo mínimo; llamar desde OTRO hilo caller.
    ahora[0] = ahora[0] + timedelta(seconds=40)
    res_hilo: list[Any] = []
    t = threading.Thread(target=lambda: res_hilo.append(scraper.scrape(config)))
    t.start()
    t.join()

    assert len(res_hilo) == 1
    assert len(res_hilo[0].movimientos) == 1
    assert estado.aperturas == 1
    assert estado.logins == 1
    assert estado.volver_home_llamadas == 1
    assert estado.cierres == 0
    assert len(set(estado.hilos)) == 1
    pasos = [p["paso"] for p in (scraper.ultima_traza or {}).get("pasos", [])]
    assert "sesion_tibia_reutilizada" in pasos


def test_sesion_tibia_reautentica_automaticamente_si_expiro_en_lectura(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]

    scraper = BankScraper(
        session_factory=lambda _cfg: _SesionTibiaFalsa(estado),
        vault=_VaultPrueba(),
        reloj=lambda: ahora[0],
        warm_session=True,
    )

    scraper.scrape(config)
    assert estado.logins == 1

    # Simulamos que la sesión tibia expiró justo cuando fue a leer tarjetas.
    ahora[0] = ahora[0] + timedelta(seconds=40)
    estado.expirar_en_siguiente_lectura = True

    res2 = scraper.scrape(config)
    assert len(res2.movimientos) == 1
    assert estado.aperturas == 2
    assert estado.logins == 2
    assert estado.cierres == 1


def test_runner_tibia_hace_keepalive_y_cierra_tras_idle_ttl() -> None:
    estado = _EstadoCompartido()
    runner = WarmBrowserRunner(clave="test:idle", keepalive_s=0.04, idle_ttl_s=0.14)
    try:
        runner.ejecutar(
            lambda slot: (
                setattr(slot, "session", _SesionTibiaFalsa(estado)),
                setattr(slot, "autenticada", True),
            )
        )
        time.sleep(0.26)
        assert estado.mantener_llamadas >= 1
        assert estado.cierres == 1
    finally:
        runner.cerrar()


def test_fallo_de_credenciales_descarta_sesion_tibia(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)

    class _SesionCredencialMala(_SesionTibiaFalsa):
        def enviar_login(self) -> None:
            raise BankScrapeError(CODIGO_CREDENCIAL_INVALIDA, "clave inválida")

    scraper = BankScraper(
        session_factory=lambda _cfg: _SesionCredencialMala(estado),
        vault=_VaultPrueba(),
        warm_session=True,
    )

    with pytest.raises(BankScrapeError) as exc_info:
        scraper.scrape(config)

    assert exc_info.value.codigo == CODIGO_CREDENCIAL_INVALIDA
    assert estado.cierres == 1

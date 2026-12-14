"""Pruebas de la recuperación por reconexión del scraper bancario.

Cubren: el puerto de depuración por nodo, el interruptor `BANK_RECONEXION`, la
limpieza quirúrgica del Chrome huérfano antes de un arranque nuevo, el método
`recuperar_pagina` de la sesión real, y el flujo completo de reuso/recuperación
que evita re-loguearse cuando el navegador sigue vivo.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from motoshop_api.erp.bankreconciliation import scraper as scraper_module
from motoshop_api.erp.bankreconciliation.node_config import NodeConfig, load_node_config
from motoshop_api.erp.bankreconciliation.scraper import (
    CONTRATO_PORTAAL,
    BankScraper,
    PlaywrightPortalSession,
)
from motoshop_api.erp.bankreconciliation.vault import Entry
from motoshop_api.erp.bankreconciliation.warm_session import cerrar_todas_sesiones_tibias

BASE = "https://svpersonas.apps.bancolombia.com"
AUTH_URL = f"{BASE}/autenticacion"
HOME_URL = f"{BASE}/home"
MOV_URL = f"{BASE}/detalles-y-movimientos/cuentas"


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


# --------------------------------------------------------------------------- #
# Helpers puros                                                                #
# --------------------------------------------------------------------------- #


def test_puerto_cdp_por_defecto_es_estable_por_tenant(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(scraper_module.ENV_CDP_PORT, raising=False)
    cfg = _config(tmp_path, "masvital")
    p1 = scraper_module._puerto_cdp(cfg)
    p2 = scraper_module._puerto_cdp(cfg)
    assert p1 == p2  # determinista
    base = scraper_module._PUERTO_CDP_POR_DEFECTO
    assert base <= p1 < base + 200


def test_puerto_cdp_respeta_la_variable_de_entorno(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(scraper_module.ENV_CDP_PORT, "9410")
    assert scraper_module._puerto_cdp(_config(tmp_path)) == 9410


def test_puerto_cdp_ignora_valor_invalido(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(scraper_module.ENV_CDP_PORT, "no-es-un-numero")
    cfg = _config(tmp_path)
    assert scraper_module._puerto_cdp(cfg) == scraper_module._puerto_cdp(cfg)


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [("", True), ("1", True), ("true", True), ("0", False), ("false", False), ("off", False)],
)
def test_reconexion_habilitada_segun_entorno(monkeypatch, valor: str, esperado: bool) -> None:
    if valor == "":
        monkeypatch.delenv(scraper_module.ENV_RECONEXION, raising=False)
    else:
        monkeypatch.setenv(scraper_module.ENV_RECONEXION, valor)
    assert scraper_module._reconexion_habilitada() is esperado


def test_abrir_contexto_agrega_el_puerto_de_reconexion(tmp_path: Path, monkeypatch) -> None:
    class _Contexto:
        pages: list[object] = []

        def route(self, *_a: object) -> None:
            return None

        def on(self, *_a: object) -> None:
            return None

    class _Chromium:
        def launch_persistent_context(self, **kwargs: object) -> _Contexto:
            self.kwargs = kwargs
            return _Contexto()

    class _Gestor:
        chromium = _Chromium()

    gestor = _Gestor()
    monkeypatch.setattr(scraper_module, "_area_de_trabajo", lambda: (1366, 728))
    scraper_module._abrir_contexto(gestor, _config(tmp_path), motor="patchright", puerto=9377)
    args = gestor.chromium.kwargs["args"]
    assert "--remote-debugging-port=9377" in args

    gestor2 = _Gestor()
    scraper_module._abrir_contexto(gestor2, _config(tmp_path), motor="patchright", puerto=None)
    args2 = gestor2.chromium.kwargs["args"]
    assert not any(str(a).startswith("--remote-debugging-port") for a in args2)


def test_limpieza_previa_no_lanza_y_fuera_de_windows_no_hace_nada(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(scraper_module.sys, "platform", "linux", raising=False)
    cfg = _config(tmp_path)
    assert scraper_module._pids_chrome_del_perfil(cfg.profile_dir) == []
    # No debe levantar aunque el perfil no tenga nada que limpiar.
    log = scraper_module.obtener_logger_scraper(__name__)
    scraper_module._preparar_lanzamiento_limpio(cfg, log)


class _PaginaConCierre:
    def __init__(self, url: str = "about:blank", *, cerrada: bool = False) -> None:
        self.url = url
        self._cerrada = cerrada

    def is_closed(self) -> bool:
        return self._cerrada

    def close(self) -> None:
        self._cerrada = True


class _ContextoConPopups:
    """Contexto que dispara el evento `page` al abrir una pestaña, como Playwright."""

    def __init__(self, iniciales: list[_PaginaConCierre]) -> None:
        self.pages = list(iniciales)
        self._handler: Any = None

    def on(self, evento: str, handler: Any) -> None:
        if evento == "page":
            self._handler = handler

    def abrir_pagina(self, pagina: _PaginaConCierre) -> _PaginaConCierre:
        self.pages.append(pagina)
        if self._handler is not None:
            self._handler(pagina)
        return pagina


def test_cerrar_popups_cierra_popunder_pero_conserva_la_recuperacion() -> None:
    principal = _PaginaConCierre(HOME_URL)
    ctx = _ContextoConPopups([principal])
    scraper_module._cerrar_popups(ctx)

    # Pop-under mientras la principal sigue viva -> se cierra.
    popunder = _PaginaConCierre("https://es.aliexpress.com/?aff_fcid=x")
    ctx.abrir_pagina(popunder)
    assert popunder.is_closed() is True

    # La principal murió; una pestaña de recuperación NO debe auto-cerrarse.
    principal._cerrada = True
    recuperacion = _PaginaConCierre(HOME_URL)
    ctx.abrir_pagina(recuperacion)
    assert recuperacion.is_closed() is False


# --------------------------------------------------------------------------- #
# recuperar_pagina sobre la sesión real                                        #
# --------------------------------------------------------------------------- #


class _PaginaFalsa:
    def __init__(self, url: str, *, cerrada: bool = False, texto: str = "Tus productos") -> None:
        self.url = url
        self._cerrada = cerrada
        self._texto = texto

    def is_closed(self) -> bool:
        return self._cerrada

    def goto(self, url: str, **_kw: object) -> None:
        self.url = url

    def locator(self, _sel: str) -> Any:
        texto = self._texto

        class _Loc:
            def inner_text(self) -> str:
                return texto

        return _Loc()


class _BrowserFalso:
    def __init__(self, conectado: bool) -> None:
        self._conectado = conectado

    def is_connected(self) -> bool:
        return self._conectado


class _ContextoFalso:
    def __init__(
        self,
        nueva: _PaginaFalsa,
        *,
        conectado: bool = True,
        pages: list[_PaginaFalsa] | None = None,
    ) -> None:
        self._nueva = nueva
        self.browser = _BrowserFalso(conectado)
        self.new_page_llamadas = 0
        self.pages = pages if pages is not None else []

    def new_page(self) -> _PaginaFalsa:
        self.new_page_llamadas += 1
        return self._nueva


def test_recuperar_pagina_abre_pestana_nueva_y_queda_autenticada() -> None:
    muerta = _PaginaFalsa(MOV_URL, cerrada=True)
    viva = _PaginaFalsa(HOME_URL)
    contexto = _ContextoFalso(viva)
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=contexto,
        pagina=muerta,
        contrato=CONTRATO_PORTAAL,
        base_url=BASE,
        puerto_cdp=9333,
    )

    assert sesion.recuperar_pagina() is True
    assert sesion._pagina is viva
    assert contexto.new_page_llamadas == 1


def test_recuperar_pagina_reutiliza_una_pestana_viva_sin_abrir_otra() -> None:
    # La pestaña en uso murió, pero el contexto conserva OTRA pestaña viva: la
    # recuperación la reutiliza en vez de abrir una nueva (que el cierra-pop-ups
    # mataría mientras la otra sigue viva).
    muerta = _PaginaFalsa(MOV_URL, cerrada=True)
    viva_existente = _PaginaFalsa(HOME_URL)
    nunca = _PaginaFalsa(HOME_URL)
    contexto = _ContextoFalso(nunca, pages=[muerta, viva_existente])
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=contexto,
        pagina=muerta,
        contrato=CONTRATO_PORTAAL,
        base_url=BASE,
        puerto_cdp=9333,
    )

    assert sesion.recuperar_pagina() is True
    assert sesion._pagina is viva_existente
    assert contexto.new_page_llamadas == 0, "no debió abrir una pestaña nueva"


def test_recuperar_pagina_falla_si_vuelve_a_la_autenticacion() -> None:
    muerta = _PaginaFalsa(MOV_URL, cerrada=True)
    # La pestaña nueva cae en /autenticacion -> la sesión ya no está logueada.
    expulsada = _PaginaFalsa(AUTH_URL, texto="Iniciar sesión")
    contexto = _ContextoFalso(expulsada)
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=contexto,
        pagina=muerta,
        contrato=CONTRATO_PORTAAL,
        base_url=BASE,
        puerto_cdp=9333,
    )
    # goto llevaría a /home, pero si el banco reexpulsa dejamos la url en auth.
    expulsada.goto = lambda _u, **_k: setattr(expulsada, "url", AUTH_URL)  # type: ignore[assignment]

    assert sesion.recuperar_pagina() is False


def test_navegador_vivo_refleja_la_conexion_del_navegador() -> None:
    viva = _PaginaFalsa(HOME_URL)
    sesion_ok = PlaywrightPortalSession(
        gestor=None,
        contexto=_ContextoFalso(viva, conectado=True),
        pagina=viva,
        contrato=CONTRATO_PORTAAL,
        base_url=BASE,
    )
    assert sesion_ok.navegador_vivo() is True

    sesion_muerta = PlaywrightPortalSession(
        gestor=None,
        contexto=_ContextoFalso(viva, conectado=False),
        pagina=viva,
        contrato=CONTRATO_PORTAAL,
        base_url=BASE,
        puerto_cdp=None,  # sin puerto no hay respaldo: queda en 'no vivo'
    )
    assert sesion_muerta.navegador_vivo() is False


# --------------------------------------------------------------------------- #
# Flujo completo: reuso y recuperación sin re-login                            #
# --------------------------------------------------------------------------- #


class _Estado:
    def __init__(self) -> None:
        self.aperturas = 0
        self.logins = 0
        self.cierres = 0
        self.recuperaciones = 0
        self.viva = True
        self.autenticado = False
        self.navegador_ok = True
        self.recupera_ok = True
        self.fallar_lectura_una_vez = False


class _SesionFalsa:
    """Sesión de prueba con el contrato completo + recuperación por reconexión."""

    def __init__(self, estado: _Estado) -> None:
        self.e = estado
        self._url = AUTH_URL
        estado.aperturas += 1

    def ir_a_autenticacion(self) -> None:
        self._url = AUTH_URL

    def escribir_credenciales(self, _u: str, _c: str) -> None:
        self.e.logins += 1

    def enviar_login(self) -> None:
        self.e.autenticado = True
        self._url = HOME_URL

    def enviar_formulario(self) -> None:
        self.enviar_login()

    def hay_codigo_otp(self) -> bool:
        return False

    def escribir_codigo_otp(self, _codigo: str) -> None:
        pass

    def ir_a_home(self) -> None:
        self._url = HOME_URL

    def ir_a_movimientos(self) -> None:
        self._url = MOV_URL

    def url_actual(self) -> str:
        return self._url

    def texto_visible(self) -> str:
        return "Tus productos" if self.e.autenticado else "Iniciar sesión"

    def tarjetas_de_cuenta(self) -> list[str]:
        if self.e.fallar_lectura_una_vez:
            self.e.fallar_lectura_una_vez = False
            raise RuntimeError("Target page, context or browser has been closed")
        return ["MasVital"]

    def abrir_cuenta(self, _etiqueta: str) -> None:
        pass

    def filas_de_movimientos(self) -> list[list[str]]:
        return [["21 oct 2026", "21 oct 2026", "PAGO QR JUAN", "0092055984", "$ 40.000,00"]]

    def hay_pagina_siguiente(self) -> bool:
        return False

    def ir_a_pagina_siguiente(self) -> None:
        pass

    def responder_inactividad(self) -> bool:
        return False

    def resolver_conflicto_sesion(self) -> bool:
        return False

    def esta_viva(self) -> bool:
        return self.e.viva

    def sesion_autenticada_aparente(self, _path_auth: str = "/autenticacion") -> bool:
        return self.e.viva and self.e.autenticado

    def volver_a_home_spa(self, _path_home: str = "/home") -> bool:
        self._url = HOME_URL
        return True

    def mantener_viva_en_idle(self) -> bool:
        return self.e.viva

    def navegador_vivo(self) -> bool:
        return self.e.navegador_ok

    def recuperar_pagina(self) -> bool:
        self.e.recuperaciones += 1
        if self.e.recupera_ok:
            self.e.viva = True
            self.e.autenticado = True
            self._url = HOME_URL
            return True
        return False

    def cerrar(self) -> None:
        self.e.cierres += 1


def _scraper(estado: _Estado, reloj: list[datetime]) -> BankScraper:
    return BankScraper(
        session_factory=lambda _cfg: _SesionFalsa(estado),
        vault=_VaultPrueba(),
        reloj=lambda: reloj[0],
        warm_session=True,
    )


def test_recupera_la_sesion_viva_sin_volver_a_loguearse(tmp_path: Path) -> None:
    estado = _Estado()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]
    scraper = _scraper(estado, ahora)

    assert len(scraper.scrape(config).movimientos) == 1
    assert (estado.aperturas, estado.logins) == (1, 1)

    # La pestaña murió pero el navegador sigue vivo y es recuperable.
    estado.viva = False
    estado.navegador_ok = True
    estado.recupera_ok = True
    ahora[0] += timedelta(seconds=60)

    assert len(scraper.scrape(config).movimientos) == 1
    assert estado.recuperaciones >= 1
    assert estado.aperturas == 1, "no debió abrir un navegador nuevo"
    assert estado.logins == 1, "no debió volver a iniciar sesión"


def test_crash_del_target_conserva_la_sesion_para_el_reintento(tmp_path: Path) -> None:
    estado = _Estado()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]
    scraper = _scraper(estado, ahora)

    scraper.scrape(config)
    assert (estado.aperturas, estado.logins, estado.cierres) == (1, 1, 0)

    # La lectura revienta con un error crudo (como TargetClosedError).
    estado.fallar_lectura_una_vez = True
    ahora[0] += timedelta(seconds=60)
    with pytest.raises(Exception):  # noqa: B017 - se re-lanza el error crudo
        scraper.scrape(config)
    # La sesión NO se cerró: se conservó recuperada para el reintento.
    assert estado.logins == 1
    assert estado.cierres == 0
    assert estado.recuperaciones >= 1

    # El reintento reusa la sesión recuperada y lee, sin re-login.
    ahora[0] += timedelta(seconds=60)
    assert len(scraper.scrape(config).movimientos) == 1
    assert (estado.aperturas, estado.logins) == (1, 1)


def test_si_el_navegador_murio_se_reautentica(tmp_path: Path) -> None:
    estado = _Estado()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]
    scraper = _scraper(estado, ahora)

    scraper.scrape(config)
    assert (estado.aperturas, estado.logins) == (1, 1)

    # Pestaña muerta Y navegador caído: no hay nada que recuperar.
    estado.viva = False
    estado.navegador_ok = False
    ahora[0] += timedelta(seconds=60)

    assert len(scraper.scrape(config).movimientos) == 1
    assert estado.aperturas == 2, "debió abrir un navegador nuevo"
    assert estado.logins == 2, "debió re-autenticarse"


def test_con_reconexion_desactivada_se_reautentica_aunque_sea_recuperable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv(scraper_module.ENV_RECONEXION, "0")
    estado = _Estado()
    config = _config(tmp_path)
    ahora = [datetime(2026, 10, 21, 12, 0, 0)]
    scraper = _scraper(estado, ahora)
    assert scraper._reconexion is False

    scraper.scrape(config)
    assert (estado.aperturas, estado.logins) == (1, 1)

    # Recuperable, pero con la reconexión apagada el nodo vuelve a loguearse.
    estado.viva = False
    estado.navegador_ok = True
    estado.recupera_ok = True
    ahora[0] += timedelta(seconds=60)

    assert len(scraper.scrape(config).movimientos) == 1
    assert estado.recuperaciones == 0
    assert estado.aperturas == 2
    assert estado.logins == 2

"""Tests del contrato del portal y del scraper DOM (slice S5).

**Todo es offline**: los fixtures de `tests/fixtures/bank/` son una
APROXIMACIÓN del DOM real (ver el README de ese directorio). Ningún test abre
un navegador ni una red; la sesión del portal es un doble (`PortalFalso`).

Lo que se verifica aquí:

* la cuenta se abre **por etiqueta**, nunca por índice;
* todo fallo del portal deja **cero movimientos** y un código explícito;
* el código OTP se pide en la **consola del nodo** y no se persiste ni se
  registra;
* el nodo se serializa con un **lock** y un **intervalo mínimo**.
"""

from __future__ import annotations

import datetime
import importlib.util
import logging
import stat
import sys
from pathlib import Path

import pytest

from motoshop_api.erp.bankreconciliation import scraper as scraper_module
from motoshop_api.erp.bankreconciliation.node_config import (
    REPO_ROOT,
    NodeConfig,
    load_node_config,
)
from motoshop_api.erp.bankreconciliation.portal_pages import CONTRATO_PORTAAL, PortalContract
from motoshop_api.erp.bankreconciliation.scraper import (
    BankScrapeError,
    BankScraper,
    PlaywrightPortalSession,
    SessionSlotError,
    acquire_session_slot,
)
from motoshop_api.erp.bankreconciliation.store import FakeBankStore
from motoshop_api.erp.bankreconciliation.vault import Entry, VaultNotFound
from motoshop_api.erp.bankreconciliation.worker import olvidar_cache_scrape
from tests.bank_fakes import PortalFalso, leer_fixture


@pytest.fixture(autouse=True)
def _cache_scrape_limpio():
    """Cada test arranca sin la lectura cacheada de otro."""
    olvidar_cache_scrape()
    yield
    olvidar_cache_scrape()


ETIQUETA_TENANT = "MasVital"
ETIQUETA_OTRO_TENANT = "Distribuidora del Norte S.A."


class _VaultFalso:
    """Vault de prueba: entrega la credencial o falla como el vault real."""

    def __init__(self, con_entrada: bool = True) -> None:
        self.con_entrada = con_entrada
        self.peticiones: list[str] = []

    def get_entry(self, name: str) -> Entry:
        self.peticiones.append(name)
        if not self.con_entrada:
            raise VaultNotFound("no existe la entrada")
        return Entry(
            username="usuario_secreto",
            password="clave_secreta_123",
            updated_at=datetime.datetime(2026, 1, 1, 12, 0, 0),
        )


def _config(
    tmp_path: Path,
    *,
    tenant: str = "masvital",
    etiqueta: str = ETIQUETA_TENANT,
    ventana_amplia: bool = True,
) -> NodeConfig:
    """Configuración de un nodo con el perfil fuera del repo."""
    env = {
        "BANK_SCRAPER_ENABLED": "true",
        "BANK_TENANT": tenant,
        "BANK_ACCOUNT_LABEL": etiqueta,
        "BANK_CREDENTIAL_ENTRY": f"bancolombia-{tenant}",
        "BANK_PROFILE_DIR": str(tmp_path / "perfil"),
    }
    if ventana_amplia:
        # Los fixtures son una captura REAL del portal (21 oct 2026): la
        # ventana tiene que cubrir esa fecha.
        env["BANK_WINDOW_START"] = "2026-01-01"
        env["BANK_WINDOW_END"] = "2026-12-31"
    return load_node_config(env)


def _sesion(**extra) -> PortalFalso:
    """Portal falso con las dos páginas de movimientos de los fixtures."""
    return PortalFalso(
        cuentas_html=leer_fixture("cuentas.html"),
        paginas_html=[
            leer_fixture("movimientos_pagina1.html"),
            leer_fixture("movimientos_pagina2.html"),
        ],
        **extra,
    )


def _scraper(sesion: PortalFalso, vault: _VaultFalso | None = None, **extra) -> BankScraper:
    """Scraper con la sesión y el vault de prueba inyectados."""
    return BankScraper(
        session_factory=lambda _config: sesion,
        vault=vault or _VaultFalso(),
        **extra,
    )


def _cargar_script():
    """Carga `scripts/bank_sync.py` como módulo (no es un paquete instalable)."""
    ruta = Path(__file__).resolve().parents[1] / "scripts" / "bank_sync.py"
    spec = importlib.util.spec_from_file_location("bank_sync", ruta)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


# --- Selección de la cuenta por etiqueta ---


def test_cuenta_se_selecciona_por_etiqueta_y_nunca_por_indice(tmp_path: Path) -> None:
    """La cuenta del tenant es la segunda del DOM: se abre por etiqueta."""
    sesion = _sesion()
    config = _config(tmp_path)

    resultado = _scraper(sesion).scrape(config)

    assert sesion.cuenta_abierta == ETIQUETA_TENANT
    assert sesion.tarjetas_de_cuenta() == [ETIQUETA_OTRO_TENANT, ETIQUETA_TENANT]
    assert resultado.cuenta == ETIQUETA_TENANT


def test_tarjetas_de_cuenta_ignora_copias_ocultas_y_devuelve_solo_visibles() -> None:
    """Filtra el botón oculto, pero conserva su etiqueta hija aria-hidden."""

    class _Etiqueta:
        def __init__(self, texto: str, aria_oculta: bool) -> None:
            self._texto = texto
            self.aria_oculta = aria_oculta

        def inner_text(self) -> str:
            return self._texto

    class _Tarjeta:
        def __init__(
            self,
            texto: str,
            visible: bool,
            aria_oculto: bool,
            etiqueta_aria_oculta: bool = True,
        ) -> None:
            self.etiqueta = _Etiqueta(texto, etiqueta_aria_oculta)
            self._visible = visible
            self._aria_oculto = aria_oculto
            self._scripts: list[str] = []
            self.clics = 0

        def is_visible(self) -> bool:
            return self._visible

        def inner_text(self, timeout: int | None = None) -> str:
            return f"{self.etiqueta.inner_text()}\nAhorros"

        def evaluate(self, script: str) -> bool:
            self._scripts.append(script)
            return self._aria_oculto

        def click(self) -> None:
            self.clics += 1

    class _TarjetaQueFalla(_Tarjeta):
        def is_visible(self) -> bool:
            raise RuntimeError("visibilidad no disponible")

    class _Localizador:
        def __init__(self, elementos: list[object]) -> None:
            self._elementos = elementos

        def all(self) -> list[object]:
            return self._elementos

        def count(self) -> int:
            return len(self._elementos)

        @property
        def first(self):
            return self._elementos[0]

        def inner_text(self) -> str:
            return self.first.inner_text()

    class _Sesion:
        def __init__(self, tarjetas: list[_Tarjeta]) -> None:
            self.tarjetas = tarjetas

        def _spec(self, nombre: str) -> str:
            return nombre

        def _localizar(self, spec: str, raiz: _Tarjeta | None = None) -> _Localizador:
            if spec == "account_cards":
                return _Localizador(list(self.tarjetas))
            if spec == "account_card_label" and raiz is not None:
                return _Localizador([raiz.etiqueta])
            return _Localizador([])

        def _llamar(self, accion, *args, **kwargs):
            return accion(*args, **kwargs)

        def _etiqueta_de(self, tarjeta: _Tarjeta) -> str:
            return PlaywrightPortalSession._etiqueta_de(self, tarjeta)

        def _hit_test(self, _tarjeta: _Tarjeta) -> None:
            return None

        def _click_acotado(self, tarjeta: _Tarjeta, _timeout: int) -> None:
            tarjeta.click()

        _esta_oculto_para_aria = staticmethod(
            PlaywrightPortalSession._esta_oculto_para_aria
        )

    tarjetas = [
        _Tarjeta(ETIQUETA_TENANT, True, False),  # botón visible; etiqueta hija aria-hidden
        _Tarjeta(ETIQUETA_TENANT, False, False),  # copia CSS oculta
        _TarjetaQueFalla(ETIQUETA_TENANT, True, False),  # visibilidad ilegible
        _Tarjeta(ETIQUETA_TENANT, True, True),  # botón dentro de copia aria-hidden
        _Tarjeta(ETIQUETA_OTRO_TENANT, True, False),
    ]
    sesion = _Sesion(tarjetas)
    assert PlaywrightPortalSession.tarjetas_de_cuenta(sesion) == [
        ETIQUETA_TENANT,
        ETIQUETA_OTRO_TENANT,
    ]
    assert tarjetas[0].etiqueta.aria_oculta is True
    assert any("aria-hidden" in script for script in tarjetas[0]._scripts)
    assert PlaywrightPortalSession.tarjetas_de_cuenta(_Sesion(tarjetas[1:4])) == []

    PlaywrightPortalSession.abrir_cuenta(sesion, ETIQUETA_TENANT)

    assert tarjetas[0].clics == 1
    assert all(tarjeta.clics == 0 for tarjeta in tarjetas[1:])

    with pytest.raises(BankScrapeError) as error:
        PlaywrightPortalSession.abrir_cuenta(_Sesion([]), ETIQUETA_TENANT)
    assert error.value.codigo == "cuenta_no_encontrada"


def test_selector_de_cuenta_apunta_al_boton_y_al_nombre_hijo() -> None:
    """El nombre puede ser aria-hidden; la tarjeta clicable es el padre."""
    assert CONTRATO_PORTAAL.account_cards.css == (
        "div.account-item__account[role='button']"
    )
    assert CONTRATO_PORTAAL.account_card_label.css == (
        "p.bc-mb-1.bc-cibsans-font-style-4-bold.text-ellipsis"
    )


def test_campos_de_login_solo_seleccionan_inputs_visibles() -> None:
    """Evita hacer click en un input que no está visible en el formulario."""
    usuario_css = CONTRATO_PORTAAL.login_usuario.css or ""
    clave_css = CONTRATO_PORTAAL.login_clave.css or ""
    assert "input#username:visible" in usuario_css
    assert "input[formcontrolname='username']:visible" in usuario_css
    assert "input#password:visible" in clave_css
    assert "input[formcontrolname='password']:visible" in clave_css


class _CampoLogin:
    """Campo de login falso: registra esperas, clics y la caja para el mouse."""

    def __init__(self) -> None:
        self.timeouts: list[int | None] = []
        self.waits: list[tuple[str, int]] = []

    @property
    def first(self):
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, *, state: str, timeout: int) -> None:
        self.waits.append((state, timeout))

    def click(self, timeout: int | None = None) -> None:
        self.timeouts.append(timeout)

    def input_value(self) -> str:
        return ""

    def press_sequentially(self, _valor: str, *, delay: int) -> None:
        raise AssertionError("con teclado de página se teclea tecla por tecla")

    def press(self, _tecla: str) -> None:
        return None

    def bounding_box(self, timeout: int | None = None) -> dict[str, float]:
        return {"x": 100.0, "y": 200.0, "width": 300.0, "height": 40.0}


class _TecladoFalso:
    def __init__(self) -> None:
        self.teclas: list[tuple[str, int]] = []

    def type(self, texto: str, *, delay: int = 0) -> None:
        self.teclas.append((texto, delay))


class _MouseFalso:
    def __init__(self) -> None:
        self.movimientos: list[tuple[float, float, int]] = []

    def move(self, x: float, y: float, *, steps: int) -> None:
        self.movimientos.append((x, y, steps))


class _PaginaLogin:
    def __init__(self, huella: dict[str, object] | None = None) -> None:
        self.campos: list[_CampoLogin] = []
        self.keyboard = _TecladoFalso()
        self.mouse = _MouseFalso()
        self._huella = huella

    def locator(self, _selector: str) -> _CampoLogin:
        campo = _CampoLogin()
        self.campos.append(campo)
        return campo

    def _otro_localizador(self, *_args: object, **_kwargs: object) -> _CampoLogin:
        return self.locator("")

    get_by_role = get_by_text = get_by_label = get_by_test_id = _otro_localizador

    def evaluate(self, _script: str) -> dict[str, object]:
        if self._huella is None:
            raise RuntimeError("sin página")
        return self._huella


class _CampoLoginFalla(_CampoLogin):
    """Campo cuyo `wait_for` falla: Angular no alcanzó a pintarlo."""

    def wait_for(self, *, state: str, timeout: int) -> None:
        self.waits.append((state, timeout))
        raise RuntimeError("angular no pintó el campo")


class _PaginaLoginConRecarga(_PaginaLogin):
    """Login donde Angular no pinta el campo de usuario hasta recargar una vez."""

    def __init__(self, huella: dict[str, object] | None = None) -> None:
        super().__init__(huella)
        self.recargas = 0
        self._fallar_usuario = True

    def goto(self, _url: str, *, wait_until: str | None = None) -> None:
        self.recargas += 1

    def locator(self, selector: str) -> _CampoLogin:
        if self._fallar_usuario and "username" in selector:
            self._fallar_usuario = False
            campo = _CampoLoginFalla()
            self.campos.append(campo)
            return campo
        return super().locator(selector)


def _sesion_login(pagina: _PaginaLogin):
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    return PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )


def test_escribir_credenciales_espera_angular_y_acota_clicks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Espera los campos visibles y deja que terminen de estabilizarse."""
    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    pagina = _PaginaLogin()

    _sesion_login(pagina).escribir_credenciales("usuario-de-prueba", "clave-de-prueba")

    assert [campo.waits for campo in pagina.campos] == [
        [("visible", 45_000)],
        [("visible", 45_000)],
    ]
    assert [campo.timeouts for campo in pagina.campos] == [[15_000], [15_000]]


def test_login_recarga_una_vez_si_angular_no_pinta_el_campo_de_usuario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render a medias (RAM ajustada): recarga el login UNA vez y entra."""
    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    pagina = _PaginaLoginConRecarga()

    _sesion_login(pagina).escribir_credenciales("usuario1", "4321")

    assert pagina.recargas == 1, "recargó el login exactamente una vez"
    tecleado = "".join(tecla for tecla, _ in pagina.keyboard.teclas)
    assert tecleado == "usuario14321", "tecleó bien tras la recarga"


def test_login_no_recarga_si_esta_desactivado_y_propaga_el_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Con `BANK_LOGIN_RECARGA_REINTENTO=0` no recarga: propaga el error claro."""
    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    monkeypatch.setenv("BANK_LOGIN_RECARGA_REINTENTO", "0")
    pagina = _PaginaLoginConRecarga()

    with pytest.raises(scraper_module.BankScrapeError) as exc:
        _sesion_login(pagina).escribir_credenciales("usuario1", "4321")

    assert exc.value.codigo == scraper_module.CODIGO_PORTAL_NO_DISPONIBLE
    assert pagina.recargas == 0, "no recargó"


def test_timeouts_de_login_configurables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Los timeouts del login se suben por entorno y validan mínimos."""
    monkeypatch.setenv("BANK_LOGIN_CAMPO_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("BANK_LOGIN_BOTON_TIMEOUT_SECONDS", "30")
    assert scraper_module._login_campo_timeout_ms() == 60_000
    assert scraper_module._login_boton_timeout_s() == 30.0

    # Valor inválido o por debajo del mínimo -> vuelve al valor por defecto.
    monkeypatch.setenv("BANK_LOGIN_CAMPO_TIMEOUT_SECONDS", "no-numero")
    assert scraper_module._login_campo_timeout_ms() == int(
        scraper_module._DEFAULT_LOGIN_CAMPO_TIMEOUT_S * 1000
    )
    monkeypatch.setenv("BANK_LOGIN_BOTON_TIMEOUT_SECONDS", "0")
    assert scraper_module._login_boton_timeout_s() == scraper_module._DEFAULT_LOGIN_BOTON_TIMEOUT_S


def test_login_campo_timeout_por_defecto_es_45s() -> None:
    """El default del campo subió de 20 s a 45 s para el render lento de Angular."""
    assert scraper_module._DEFAULT_LOGIN_CAMPO_TIMEOUT_S == 45.0
    assert scraper_module._login_campo_timeout_ms() == 45_000


@pytest.mark.parametrize("valor", [None, "", "inmediato", "otra-cosa"])
def test_login_escribe_de_inmediato_por_defecto(
    monkeypatch: pytest.MonkeyPatch, valor: str | None
) -> None:
    """Usuario y clave de corrido: sin pausas, sin mouse y sin tecla por tecla."""
    if valor is None:
        monkeypatch.delenv(scraper_module.ENV_LOGIN_RITMO, raising=False)
    else:
        monkeypatch.setenv(scraper_module.ENV_LOGIN_RITMO, valor)
    pausas: list[float] = []
    monkeypatch.setattr(scraper_module.time, "sleep", pausas.append)
    pagina = _PaginaLogin()
    sesion = _sesion_login(pagina)

    sesion.escribir_credenciales("usuario1", "4321")
    sesion.enviar_login()

    assert pagina.keyboard.teclas == [("usuario1", 0), ("4321", 0)]
    assert pausas == []
    assert pagina.mouse.movimientos == []
    assert any(campo.timeouts for campo in pagina.campos[2:]), "el botón se pulsa"
    assert sesion.ultimo_tiempos_auth["ritmo"] == "inmediato"
    assert "espera_u_ms" in sesion.ultimo_tiempos_auth


def test_login_teclea_y_mueve_el_mouse_a_ritmo_humano(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`BANK_LOGIN_RITMO=humano` recupera pausas, mouse y teclas variables."""
    monkeypatch.setenv(scraper_module.ENV_LOGIN_RITMO, "humano")
    pausas: list[float] = []
    monkeypatch.setattr(scraper_module.time, "sleep", pausas.append)
    pagina = _PaginaLogin()

    _sesion_login(pagina).escribir_credenciales("usuario1", "4321")

    tecleado = "".join(tecla for tecla, _ in pagina.keyboard.teclas)
    assert tecleado == "usuario14321"
    presion_min, presion_max = scraper_module.TECLA_PRESIONADA_MS
    assert all(presion_min <= presion <= presion_max for _, presion in pagina.keyboard.teclas)

    lectura_min, _ = scraper_module.PAUSA_LECTURA_LOGIN_S
    entre_min, _ = scraper_module.PAUSA_ENTRE_CAMPOS_S
    assert pausas[0] >= lectura_min, "primero lee la pantalla"
    intervalos_usuario = pausas[1 : 1 + len("usuario1")]
    u_min, u_max = scraper_module.TECLA_USUARIO_MS
    assert all(u_min / 1000 <= p <= u_max / 1000 for p in intervalos_usuario)
    assert pausas[1 + len("usuario1")] >= entre_min, "pausa entre usuario y clave"
    intervalos_clave = pausas[2 + len("usuario1") :]
    c_min, c_max = scraper_module.TECLA_CLAVE_MS
    assert len(intervalos_clave) == len("4321")
    assert all(c_min / 1000 <= p <= c_max / 1000 for p in intervalos_clave)

    assert len(pagina.mouse.movimientos) == 2
    for x, y, pasos in pagina.mouse.movimientos:
        assert 100 <= x <= 400 and 200 <= y <= 240
        assert pasos >= 12


def test_enviar_login_a_ritmo_humano_hace_pausa_y_lleva_el_mouse_al_boton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(scraper_module.ENV_LOGIN_RITMO, "humano")
    pausas: list[float] = []
    monkeypatch.setattr(scraper_module.time, "sleep", pausas.append)
    pagina = _PaginaLogin()

    _sesion_login(pagina).enviar_login()

    envio_min, envio_max = scraper_module.PAUSA_ANTES_DE_ENVIAR_S
    assert envio_min <= pausas[0] <= envio_max
    assert len(pagina.mouse.movimientos) == 1
    assert any(campo.timeouts for campo in pagina.campos), "el botón se pulsa"


def test_huella_de_login_queda_en_los_tiempos_sin_datos_personales(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    pagina = _PaginaLogin(
        huella={
            "visible": "visible",
            "foco": True,
            "webdriver": False,
            "chrome_loadtimes": "function",
            "ms_en_pagina": 9123,
            "extra": "no se copia",
        }
    )
    sesion = _sesion_login(pagina)

    sesion.escribir_credenciales("usuario-secreto", "9876")

    tiempos = sesion.ultimo_tiempos_auth
    assert tiempos["visible"] == "visible"
    assert tiempos["webdriver"] is False
    assert tiempos["chrome_loadtimes"] == "function"
    assert "extra" not in tiempos
    assert "usuario-secreto" not in repr(tiempos) and "9876" not in repr(tiempos)


def test_chrome_real_no_recibe_el_script_de_disfraz(tmp_path: Path) -> None:
    """Con Chrome real el disfraz borraba `chrome.loadTimes`: huella de robot."""

    class _Contexto:
        def __init__(self) -> None:
            self.scripts: list[str] = []
            self.pages: list[object] = []

        def add_init_script(self, script: str) -> None:
            self.scripts.append(script)

        def route(self, *_args: object) -> None:
            return None

        def on(self, *_args: object) -> None:
            return None

    class _Chromium:
        def __init__(self, falla_chrome: bool) -> None:
            self.falla_chrome = falla_chrome
            self.contexto = _Contexto()

        def launch_persistent_context(self, **kwargs: object) -> _Contexto:
            if kwargs.get("channel") == "chrome" and self.falla_chrome:
                raise RuntimeError("chrome no instalado")
            self.kwargs = kwargs
            return self.contexto

    class _Gestor:
        def __init__(self, falla_chrome: bool) -> None:
            self.chromium = _Chromium(falla_chrome)

    config = _config(tmp_path)
    real = _Gestor(falla_chrome=False)
    scraper_module._abrir_contexto(real, config)
    assert real.chromium.contexto.scripts == []

    respaldo = _Gestor(falla_chrome=True)
    scraper_module._abrir_contexto(respaldo, config)
    assert respaldo.chromium.contexto.scripts == [scraper_module._SCRIPT_SIN_AUTOMATIZACION]


def test_chrome_abre_fuera_del_escritorio_sin_viewport_emulado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """La ventana nunca se ve en la caja y la página mide la ventana real."""

    class _Contexto:
        pages: list[object] = []

        def add_init_script(self, _script: str) -> None:
            return None

        def route(self, *_args: object) -> None:
            return None

        def on(self, *_args: object) -> None:
            return None

    class _Chromium:
        def launch_persistent_context(self, **kwargs: object) -> _Contexto:
            self.kwargs = kwargs
            return _Contexto()

    class _Gestor:
        chromium = _Chromium()

    gestor = _Gestor()
    monkeypatch.setattr(scraper_module, "_area_de_trabajo", lambda: (1366, 728))
    scraper_module._abrir_contexto(gestor, _config(tmp_path))

    kwargs = gestor.chromium.kwargs
    assert kwargs["no_viewport"] is True
    assert "viewport" not in kwargs
    args = kwargs["args"]
    assert "--start-maximized" not in args, "la ventana nunca se ve en la caja"
    assert "--window-position=-32000,-32000" in args
    assert "--window-size=1366,728" in args


class _CdpFalso:
    def __init__(self, estado: str) -> None:
        self.estado = estado
        self.enviados: list[dict[str, object]] = []
        self.desconectado = False

    def send(self, metodo: str, params: dict[str, object] | None = None) -> dict[str, object]:
        if metodo == "Browser.getWindowForTarget":
            return {"windowId": 7, "bounds": {"windowState": self.estado}}
        assert metodo == "Browser.setWindowBounds"
        assert params is not None and params["windowId"] == 7
        self.enviados.append(params["bounds"])  # type: ignore[arg-type]
        return {}

    def detach(self) -> None:
        self.desconectado = True


class _ContextoCdp:
    def __init__(self, cdp: _CdpFalso) -> None:
        self.cdp = cdp

    def new_cdp_session(self, _pagina: object) -> _CdpFalso:
        return self.cdp


def _sesion_con_ventana(estado: str):
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    cdp = _CdpFalso(estado)
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=_ContextoCdp(cdp),
        pagina=object(),
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )
    return sesion, cdp


def test_mostrar_ventana_la_trae_a_pantalla_y_la_maximiza() -> None:
    sesion, cdp = _sesion_con_ventana("normal")

    sesion.mostrar_ventana()

    assert cdp.enviados == [{"left": 0, "top": 0}, {"windowState": "maximized"}]
    assert cdp.desconectado


def test_mostrar_ventana_no_toca_una_ventana_ya_maximizada() -> None:
    sesion, cdp = _sesion_con_ventana("maximized")

    sesion.mostrar_ventana()

    assert cdp.enviados == []


def test_ocultar_ventana_la_saca_del_escritorio_con_tamano_de_maximizada(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scraper_module, "_area_de_trabajo", lambda: (1366, 728))
    sesion, cdp = _sesion_con_ventana("maximized")

    sesion.ocultar_ventana()

    assert cdp.enviados == [
        {"windowState": "normal"},
        {"left": -32000, "top": -32000, "width": 1366, "height": 728},
    ]


@pytest.mark.parametrize(
    ("area", "esperado"),
    [((1366, 728), (1366, 728)), ((1920, 1040), (1920, 1040)), ((1280, 680), (1366, 728))],
)
def test_la_ventana_tiene_el_tamano_de_una_maximizada_con_minimo_del_portal(
    monkeypatch: pytest.MonkeyPatch, area: tuple[int, int], esperado: tuple[int, int]
) -> None:
    """A 1280 de ancho el portal duplica la tabla (variante mobile): mínimo 1366."""
    monkeypatch.setattr(scraper_module, "_area_de_trabajo", lambda: area)
    assert scraper_module.tamano_ventana() == esperado


def test_la_ventana_es_best_effort_sin_cdp() -> None:
    """Un contexto sin CDP (dobles, Chromium raro) no rompe el login."""
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=object(),
        pagina=object(),
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )
    sesion.mostrar_ventana()
    sesion.ocultar_ventana()


def test_esperar_cuentas_no_termina_con_una_copia_oculta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sólo la aparición de una tarjeta visible corta la espera del home."""

    class _Sesion:
        def __init__(self) -> None:
            self.llamadas = 0

        def tarjetas_de_cuenta(self) -> list[str]:
            self.llamadas += 1
            return [] if self.llamadas < 3 else [ETIQUETA_TENANT]

        def responder_inactividad(self) -> bool:
            return False

    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    sesion = _Sesion()
    scraper = BankScraper(vault=_VaultFalso())

    etiquetas = scraper._esperar_cuentas(
        sesion, _config(tmp_path), timeout=1.0  # type: ignore[arg-type]
    )

    assert etiquetas == [ETIQUETA_TENANT]
    assert sesion.llamadas >= 3


def test_etiquetas_de_distintos_tenants_solo_abre_la_del_tenant_actual(tmp_path: Path) -> None:
    """Cada nodo abre su cuenta, aunque la otra esté en la misma sesión."""
    sesion_masvital = _sesion(cuenta_esperada=ETIQUETA_TENANT)
    sesion_otro = _sesion(cuenta_esperada=ETIQUETA_OTRO_TENANT)

    _scraper(sesion_masvital).scrape(_config(tmp_path, tenant="masvital"))
    _scraper(sesion_otro).scrape(
        _config(tmp_path, tenant="distribuidora", etiqueta=ETIQUETA_OTRO_TENANT)
    )

    assert sesion_masvital.cuenta_abierta == ETIQUETA_TENANT
    assert sesion_otro.cuenta_abierta == ETIQUETA_OTRO_TENANT


def test_no_solicita_movimientos_de_la_cuenta_de_otro_tenant(tmp_path: Path) -> None:
    """Sólo se piden movimientos de la cuenta abierta (la del tenant)."""
    sesion = _sesion(cuenta_esperada=ETIQUETA_TENANT)

    _scraper(sesion).scrape(_config(tmp_path))

    assert sesion.cuentas_servidas == {ETIQUETA_TENANT}
    assert ETIQUETA_OTRO_TENANT not in sesion.cuentas_servidas


def test_etiqueta_del_tenant_ausente_falla_con_cuenta_no_encontrada_y_no_registra_movimientos(
    tmp_path: Path,
) -> None:
    """Si la etiqueta no existe, el nodo falla y no lee otra cuenta."""
    sesion = _sesion()
    store = FakeBankStore()
    config = _config(tmp_path, etiqueta="Cuenta Que No Existe")

    with pytest.raises(BankScrapeError) as error:
        _cargar_script().sincronizar(config, scraper=_scraper(sesion), store=store)

    assert error.value.codigo == "cuenta_no_encontrada"
    assert sesion.cuenta_abierta is None
    assert store.list_movimientos(config.tenant) == []


# --- Paginación y ventana ---


def test_recorre_todas_las_paginas_de_la_ventana_y_expone_pagina_y_ventana(tmp_path: Path) -> None:
    """El movimiento de la página 2 se encuentra y expone su página."""
    sesion = _sesion()
    config = _config(tmp_path)

    resultado = _scraper(sesion).scrape(config)

    assert resultado.paginas == 2
    objetivo = next(
        mov for mov in resultado.movimientos if mov.pagador_nombre == "CRISTOPHER BENAVIDES P"
    )
    assert objetivo.pagina == 2
    assert objetivo.cuenta_origen == ETIQUETA_TENANT
    assert resultado.ventana == (config.window_start, config.window_end)


def test_ventana_por_defecto_es_el_dia_en_curso(tmp_path: Path) -> None:
    """Sin `BANK_WINDOW_*` la ventana es hoy de 00:00:00 a 23:59:59."""
    config = _config(tmp_path, ventana_amplia=False)
    hoy = datetime.date.today()

    assert config.window_start == datetime.datetime.combine(hoy, datetime.time(0, 0, 0))
    assert config.window_end == datetime.datetime.combine(hoy, datetime.time(23, 59, 59))
    assert config.ventana_por_defecto == "dia"

    resultado = _scraper(_sesion()).scrape(config)
    assert resultado.ventana == (config.window_start, config.window_end)


def test_los_movimientos_fuera_de_la_ventana_no_se_ingresan(tmp_path: Path) -> None:
    """La ventana acota qué movimientos se leen del portal.

    Los fixtures son una captura real del 21 oct 2026: la ventana de esta
    prueba termina el día anterior, así que ninguno debe entrar.
    """
    env = {
        "BANK_SCRAPER_ENABLED": "true",
        "BANK_TENANT": "masvital",
        "BANK_ACCOUNT_LABEL": ETIQUETA_TENANT,
        "BANK_CREDENTIAL_ENTRY": "bancolombia-masvital",
        "BANK_PROFILE_DIR": str(tmp_path / "perfil"),
        "BANK_WINDOW_START": "2026-10-01",
        "BANK_WINDOW_END": "2026-10-20",
    }
    config = load_node_config(env)

    resultado = _scraper(_sesion()).scrape(config)

    assert resultado.movimientos == ()


# --- Perfil persistente ---


@pytest.mark.skipif(sys.platform == "win32", reason="los permisos POSIX no aplican en Windows")
def test_perfil_persistente_fuera_del_repo_y_con_permisos_700(tmp_path: Path) -> None:
    """El perfil del navegador vive fuera del repo y con permisos 700."""
    sesion = _sesion()
    config = _config(tmp_path)
    perfiles: list[Path] = []

    def factory(cfg: NodeConfig) -> PortalFalso:
        perfiles.append(cfg.profile_dir)
        return sesion

    BankScraper(session_factory=factory, vault=_VaultFalso()).scrape(config)

    perfil = config.profile_dir.resolve()
    assert perfiles == [config.profile_dir]
    assert REPO_ROOT.resolve() not in perfil.parents
    assert stat.S_IMODE(config.profile_dir.stat().st_mode) == 0o700


# --- OTP ---


def test_otp_se_solicita_en_el_nodo_y_no_se_persiste(tmp_path: Path) -> None:
    """El código se pide con `input()` en la consola y no queda en ningún lado."""
    codigo = "483920"
    pedidos: list[str] = []

    def pedir(prompt: str) -> str:
        pedidos.append(prompt)
        return codigo

    sesion = _sesion(otp_html=leer_fixture("login_otp.html"))
    config = _config(tmp_path)

    resultado = _scraper(sesion, pedir_codigo=pedir).scrape(config)

    assert pedidos, "el código OTP debe pedirlo el nodo, no el navegador"
    assert sesion.codigo_otp == codigo
    assert codigo not in repr(resultado.movimientos)
    for archivo in config.profile_dir.rglob("*"):
        if archivo.is_file():
            assert codigo.encode() not in archivo.read_bytes()


def test_el_codigo_otp_no_aparece_en_el_log(tmp_path: Path, caplog) -> None:
    """El log del nodo no contiene el código OTP."""
    codigo = "483920"

    with caplog.at_level(logging.INFO):
        _scraper(
            _sesion(otp_html=leer_fixture("login_otp.html")),
            pedir_codigo=lambda _prompt: codigo,
        ).scrape(_config(tmp_path))

    assert codigo not in caplog.text


# --- Errores del portal ---


def test_credencial_ausente_falla_con_codigo_explicito_y_no_registra_movimientos(
    tmp_path: Path,
) -> None:
    """Sin entrada en el vault el nodo no raspa: `credencial_ausente`."""
    store = FakeBankStore()
    config = _config(tmp_path)

    with pytest.raises(BankScrapeError) as error:
        _cargar_script().sincronizar(
            config, scraper=_scraper(_sesion(), vault=_VaultFalso(con_entrada=False)), store=store
        )

    assert error.value.codigo == "credencial_ausente"
    assert store.list_movements(config.tenant) == []


def test_credencial_invalida_falla_con_codigo_explicito(tmp_path: Path) -> None:
    """El portal rechaza las credenciales: `credencial_invalida`."""
    sesion = _sesion(credencial_valida=False)

    with pytest.raises(BankScrapeError) as error:
        _scraper(sesion).scrape(_config(tmp_path))

    assert error.value.codigo == "credencial_invalida"


def test_login_no_se_da_por_confirmado_si_home_rebota_a_autenticacion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un salto breve a /home seguido del regreso a login no es sesión válida."""

    class _SesionRebota:
        def __init__(self) -> None:
            self.rutas = iter(("/home", "/autenticacion"))

        def url_actual(self) -> str:
            return next(self.rutas, "/autenticacion")

        def hay_codigo_otp(self) -> bool:
            return False

        def texto_visible(self) -> str:
            return "Mensaje informativo del banco"

    monkeypatch.setattr(scraper_module.time, "sleep", lambda _segundos: None)
    resultado = _scraper(_sesion())._esperar_ingreso_o_otp(
        _SesionRebota(), timeout=1.0  # type: ignore[arg-type]
    )

    assert resultado is False


def test_login_detiene_intentos_si_bancolombia_pide_esperar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """El bloqueo temporal del banco falla sin consumir el timeout de login."""

    class _SesionConBloqueo:
        def url_actual(self) -> str:
            return "/error-page"

        def hay_codigo_otp(self) -> bool:
            return False

        def texto_visible(self) -> str:
            return "Debes esperar para volver a intentarlo"

    monkeypatch.setattr(scraper_module.time, "sleep", lambda _segundos: None)
    with pytest.raises(BankScrapeError) as error:
        _scraper(_sesion())._esperar_ingreso_o_otp(
            _SesionConBloqueo(), timeout=10.0  # type: ignore[arg-type]
        )

    assert error.value.codigo == "banco_pide_esperar"


def test_login_sin_rechazo_explicito_no_informa_credencial_invalida(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un estado ambiguo del banco no se reporta como clave incorrecta."""
    scraper = _scraper(_sesion())
    monkeypatch.setattr(scraper, "_esperar_ingreso_o_otp", lambda *_args, **_kwargs: False)

    with pytest.raises(BankScrapeError) as error:
        scraper._autenticar(
            _sesion(),
            Entry(
                username="u",
                password="p",
                updated_at=datetime.datetime(2026, 1, 1, 12, 0, 0),
            ),
        )

    assert error.value.codigo == "portal_no_disponible"
    assert "no mostró tarjetas" in str(error.value)


def test_no_espera_tarjetas_si_bancolombia_regresa_a_autenticacion(
    tmp_path: Path,
) -> None:
    """Corta el polling de 25 s al detectar que la sesión volvió al login."""

    class _SesionAutenticacion:
        def url_actual(self) -> str:
            return "/autenticacion"

        def tarjetas_de_cuenta(self) -> list[str]:
            raise AssertionError("no debe buscar tarjetas en la pantalla de login")

    with pytest.raises(BankScrapeError) as error:
        _scraper(_sesion())._esperar_cuentas(_SesionAutenticacion(), _config(tmp_path))

    assert error.value.codigo == "portal_no_disponible"
    assert "volvió a /autenticacion" in str(error.value)


def test_sesion_expirada_falla_con_codigo_explicito(tmp_path: Path) -> None:
    """La sesión caduca antes de leer movimientos: `sesion_expirada`."""
    sesion = _sesion(sesion_expirada=True)

    with pytest.raises(BankScrapeError) as error:
        _scraper(sesion).scrape(_config(tmp_path))

    assert error.value.codigo == "sesion_expirada"


def test_desafio_antibot_no_deja_movimientos_parciales(tmp_path: Path) -> None:
    """El antibot en la página 2 descarta lo leído en la página 1."""
    store = FakeBankStore()
    config = _config(tmp_path)
    sesion = _sesion(antibot_en_pagina=1)

    with pytest.raises(BankScrapeError) as error:
        _cargar_script().sincronizar(config, scraper=_scraper(sesion), store=store)

    assert error.value.codigo == "antibot"
    assert store.list_movements(config.tenant) == []


# --- Lock e intervalo ---


def test_ejecucion_concurrente_rechazada_por_lock(tmp_path: Path) -> None:
    """Dos corridas a la vez no pueden: la segunda encuentra el lock."""
    config = _config(tmp_path)

    with acquire_session_slot(config), pytest.raises(SessionSlotError) as error:
        _scraper(_sesion()).scrape(config)

    assert error.value.motivo == "ejecucion_concurrente"


def test_candado_windows_cierra_el_handle_antes_de_borrar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows no deja borrar un archivo con el descriptor abierto (WinError 32)."""
    monkeypatch.setattr(scraper_module, "fcntl", None)
    ruta = tmp_path / scraper_module.NOMBRE_LOCK
    candado = scraper_module._Candado(ruta)

    candado.adquirir()
    assert ruta.exists()

    candado.liberar()
    candado.liberar()  # idempotente: el segundo llamado no hace nada

    assert not ruta.exists()


def test_candado_reintenta_el_borrado_tras_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un antivirus puede tener el archivo tomado un instante."""
    monkeypatch.setattr(scraper_module, "fcntl", None)
    monkeypatch.setattr(scraper_module.time, "sleep", lambda _segundos: None)
    ruta = tmp_path / scraper_module.NOMBRE_LOCK
    candado = scraper_module._Candado(ruta)
    candado.adquirir()

    unlink_original = Path.unlink
    intentos = {"n": 0}

    def unlink_con_un_fallo(self: Path, *args: object, **kwargs: object) -> None:
        intentos["n"] += 1
        if intentos["n"] == 1:
            raise PermissionError(32, "El proceso no tiene acceso al archivo")
        unlink_original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "unlink", unlink_con_un_fallo)

    candado.liberar()

    assert intentos["n"] == 2
    monkeypatch.setattr(Path, "unlink", unlink_original)
    assert not ruta.exists()


def test_corrida_reciente_dentro_del_intervalo_minimo_rechazada(tmp_path: Path) -> None:
    """Dos corridas seguidas violan el intervalo mínimo de 30 s."""
    config = _config(tmp_path)
    instante = datetime.datetime(2026, 1, 1, 8, 0, 0)
    scraper = _scraper(_sesion(), reloj=lambda: instante)

    scraper.scrape(config)
    with pytest.raises(SessionSlotError) as error:
        scraper.scrape(config)

    assert error.value.motivo == "intervalo_minimo"


# --- Ingesta idempotente ---


def test_la_ingesta_es_idempotente(tmp_path: Path) -> None:
    """La segunda corrida no crea filas nuevas."""
    store = FakeBankStore()
    config = _config(tmp_path)
    instante = datetime.datetime(2026, 1, 1, 8, 0, 0)
    minutos = iter([instante, instante + datetime.timedelta(seconds=60)])

    scraper = _scraper(_sesion(), reloj=lambda: next(minutos))
    script = _cargar_script()

    primera = script.sincronizar(config, scraper=scraper, store=store)
    segunda = script.sincronizar(config, scraper=scraper, store=store)

    assert primera.nuevos > 0
    assert segunda.nuevos == 0
    assert len(store.list_movements(config.tenant)) == primera.nuevos


# --- El contrato del portal ---


def test_el_contrato_no_declara_ningun_endpoint_xhr() -> None:
    """El contrato sólo conoce las tres rutas que el operador confirmó."""
    contrato = CONTRATO_PORTAAL

    assert isinstance(contrato, PortalContract)
    assert contrato.path_auth == "/autenticacion"
    assert contrato.path_home == "/home"
    assert contrato.path_movimientos == "/detalles-y-movimientos/cuentas"
    assert not any(
        "http" in str(getattr(contrato, campo)).lower() for campo in contrato.__dataclass_fields__
    )
    assert not any(
        "endpoint" in campo or "xhr" in campo for campo in contrato.__dataclass_fields__
    )


def test_el_contrato_centraliza_los_selectores_del_portal() -> None:
    """Un rediseño del portal se corrige en `portal_pages.py` y en ningún otro lado."""
    contrato = CONTRATO_PORTAAL

    for campo in (
        "account_cards",
        "movements_tab",
        "movements_table",
        "pagination_next",
        "pagination_prev",
    ):
        assert getattr(contrato, campo) is not None


# --- Hechos verificados contra el portal real (21 oct 2026) ---


class _ElementoFalso:
    """Elemento mínimo que registra los clics."""

    def __init__(self) -> None:
        self.clics = 0

    def click(self) -> None:
        self.clics += 1

    def inner_text(self) -> str:
        return "Estoy aquí"


class _LocadorFalso:
    """Localizador mínimo: cuenta, visibilidad y elementos."""

    def __init__(
        self, elementos: list[_ElementoFalso] | None = None, texto: str = ""
    ) -> None:
        self._elementos = elementos or []
        self._texto = texto

    def all(self) -> list[_ElementoFalso]:
        return self._elementos

    def count(self) -> int:
        return len(self._elementos)

    def is_visible(self) -> bool:
        return bool(self._elementos)

    @property
    def first(self) -> _ElementoFalso:
        # En Playwright `locator.first` es una propiedad, no un método.
        return self._elementos[0]

    def inner_text(self) -> str:
        return self._texto


class _PaginaFalsa:
    """Página que registra cualquier navegación por URL."""

    def __init__(self, texto: str = "") -> None:
        self.gotos: list[str] = []
        self.texto = texto

    def goto(self, url: str, **_kwargs: object) -> None:
        self.gotos.append(url)

    def locator(self, _css: str) -> _LocadorFalso:
        return _LocadorFalso(texto=self.texto)

    def get_by_text(self, _texto: str, **_kwargs: object) -> _LocadorFalso:
        return _LocadorFalso([_ElementoFalso()])

    def get_by_role(self, _rol: str, **_kwargs: object) -> _LocadorFalso:
        return _LocadorFalso([_ElementoFalso()])


def test_ir_a_movimientos_no_navega_por_url() -> None:
    """Navegar por URL a una ruta profunda reinicia la SPA y rompe la sesión.

    El portal real pierde la sesión si se recarga una ruta profunda: vuelve al
    login. La navegación tiene que ser client-side (clic en la cuenta y clic
    en la pestaña).
    """
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    pagina = _PaginaFalsa()
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )

    sesion.ir_a_movimientos()

    assert pagina.gotos == []


def test_el_scraper_abre_la_cuenta_antes_de_los_movimientos(tmp_path: Path) -> None:
    """El orden real del portal: home → cuenta → pestaña Movimientos."""
    sesion = _sesion()

    _scraper(sesion).scrape(_config(tmp_path))

    assert sesion.acciones.index("ir_a_home") < sesion.acciones.index(
        "abrir_cuenta:MasVital"
    )
    assert sesion.acciones.index("abrir_cuenta:MasVital") < sesion.acciones.index(
        "ir_a_movimientos"
    )


def test_el_modal_de_inactividad_se_responde_por_texto() -> None:
    """El portal cancela el proceso a los 2 minutos: hay que contestar."""
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    pagina = _PaginaFalsa(texto="¿Sigues ahí? Por seguridad, cancelaremos tu proceso")
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )

    assert sesion.responder_inactividad() is True


def test_sin_modal_de_inactividad_no_hay_que_responder_nada() -> None:
    """Fuera del modal, `responder_inactividad` no hace nada."""
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    pagina = _PaginaFalsa(texto="Tus productos")
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )

    assert sesion.responder_inactividad() is False


def test_la_paginacion_real_se_lee_de_aria_disabled() -> None:
    """La paginación real son enlaces `<a>` con `aria-disabled`, no `disabled`."""
    from tests.bank_fakes import leer_fixture, paginacion_habilitada

    assert paginacion_habilitada(leer_fixture("movimientos_pagina1.html")) is True
    assert paginacion_habilitada(leer_fixture("movimientos_pagina2.html")) is False


def test_ir_a_autenticacion_navega_con_wait_until() -> None:
    """La navegación inicial SÍ puede ser por URL (antes del login).

    Regresión: `_llamar` no aceptaba `**kwargs`, así que `goto(..., wait_until=)`
    reventaba con `TypeError` y el login nunca empezaba. La suite offline no lo
    cubría porque el doble no navega.
    """
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    pagina = _PaginaFalsa()
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )

    sesion.ir_a_autenticacion()

    assert pagina.gotos == ["https://svpersonas.apps.bancolombia.com/autenticacion"]

# --- Duplicado truncado que manda el banco ---


def _movimiento(
    descripcion: str,
    *,
    valor: str = "115000.00",
    dia: datetime.date = datetime.date(2026, 10, 22),
) -> scraper_module.ScrapedMovement:
    """Movimiento con lo justo para probar el colapso de duplicados."""
    from decimal import Decimal

    return scraper_module.ScrapedMovement(
        id_externo=descripcion,
        fecha=dia,
        descripcion=descripcion,
        referencia="0092405445",
        referencia_utilizable=True,
        pagador_nombre=descripcion,
        valor=Decimal(valor),
        direccion=scraper_module.MovementDirection.INGRESO,
        es_candidato_pago=True,
        pagina=1,
        cuenta_origen=ETIQUETA_TENANT,
    )


def test_el_duplicado_truncado_del_banco_se_colapsa(tmp_path: Path) -> None:
    """El banco manda el mismo pago dos veces: nombre corto y nombre completo.

    Caso real (nodo motoshop, 2026-10-22): la API devolvio "PAGO QR VALERIA
    CASTR" y "PAGO QR VALERIA CASTRILLON SAL" con el mismo valor y referencia.
    Sin colapsarlo la verificacion veia dos candidatos y terminaba en "ambiguo".
    """
    scraper = _scraper(_sesion())
    largo = _movimiento("PAGO QR VALERIA CASTRILLON SAL")
    corto = _movimiento("PAGO QR VALERIA CASTR")

    conservados = scraper._colapsar_duplicados([largo, corto])

    assert conservados == (largo,)


def test_dos_pagos_del_mismo_valor_no_se_colapsan(tmp_path: Path) -> None:
    """Dos pagadores distintos con el mismo importe son dos pagos, no un duplicado."""
    scraper = _scraper(_sesion())
    uno = _movimiento("PAGO QR VALERIA CASTRILLON SAL")
    otro = _movimiento("PAGO QR JESUS STIVEN ROJAS MOS")

    conservados = scraper._colapsar_duplicados([uno, otro])

    assert conservados == (uno, otro)


def test_el_mismo_texto_repetido_no_se_toca(tmp_path: Path) -> None:
    """Dos filas identicas se conservan: el colapso exige un prefijo estricto."""
    scraper = _scraper(_sesion())
    fila = _movimiento("PAGO QR VALERIA CASTRILLON SAL")

    conservados = scraper._colapsar_duplicados([fila, fila])

    assert conservados == (fila, fila)


# --- Motor de automatización (BANK_MOTOR) ---


class _ContextoMotor:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.rutas: list[str] = []
        self.eventos: list[str] = []
        self.pages: list[object] = []

    def add_init_script(self, script: str) -> None:
        self.scripts.append(script)

    def route(self, patron: str, _manejador: object) -> None:
        self.rutas.append(patron)

    def on(self, evento: str, _manejador: object) -> None:
        self.eventos.append(evento)


class _GestorMotor:
    def __init__(self) -> None:
        self.contexto = _ContextoMotor()
        gestor = self

        class _Chromium:
            def launch_persistent_context(self, **kwargs: object) -> _ContextoMotor:
                gestor.kwargs = kwargs
                return gestor.contexto

        self.chromium = _Chromium()


@pytest.mark.parametrize(
    ("valor", "instalado", "esperado"),
    [
        ("", True, "patchright"),
        ("", False, "playwright"),
        ("otro", True, "patchright"),
        ("patchright", False, "patchright"),
        (" PatchRight ", True, "patchright"),
        ("playwright", True, "playwright"),
    ],
)
def test_motor_por_defecto_es_patchright_si_esta_instalado(
    monkeypatch: pytest.MonkeyPatch, valor: str, instalado: bool, esperado: str
) -> None:
    monkeypatch.setenv(scraper_module.ENV_MOTOR, valor)
    monkeypatch.setattr(scraper_module, "_patchright_disponible", lambda: instalado)
    assert scraper_module._motor_navegador() == esperado


def test_estado_motor_dice_configurado_efectivo_y_versiones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(scraper_module.ENV_MOTOR, raising=False)
    monkeypatch.setattr(scraper_module, "_patchright_disponible", lambda: True)
    monkeypatch.setattr(
        scraper_module, "_version_instalada", lambda p: "1.64.4" if p == "patchright" else None
    )

    assert scraper_module.estado_motor() == {
        "configurado": "auto",
        "efectivo": "patchright",
        "patchright": "1.64.4",
        "playwright": None,
    }


def test_patchright_abre_chrome_sin_parches_de_playwright_ni_rutas(tmp_path: Path) -> None:
    gestor = _GestorMotor()

    scraper_module._abrir_contexto(gestor, _config(tmp_path), motor="patchright")

    assert gestor.kwargs["channel"] == "chrome"
    assert gestor.kwargs["no_viewport"] is True
    assert "ignore_default_args" not in gestor.kwargs
    assert not any(str(a).startswith("--disable-blink-features") for a in gestor.kwargs["args"])
    assert gestor.contexto.rutas == [], "sin route('**/*'): no se saltan service workers"
    assert gestor.contexto.scripts == []
    assert gestor.contexto.eventos == ["page"], "los pop-up se siguen cerrando"


def test_playwright_conserva_filtro_de_navegacion_y_flags(tmp_path: Path) -> None:
    gestor = _GestorMotor()

    scraper_module._abrir_contexto(gestor, _config(tmp_path))

    assert gestor.kwargs["ignore_default_args"] == ["--enable-automation"]
    assert "--disable-blink-features=AutomationControlled" in gestor.kwargs["args"]
    assert gestor.contexto.rutas == ["**/*"]
    assert gestor.contexto.eventos == ["page"]


def test_patchright_ausente_falla_explicito_sin_caer_a_playwright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(scraper_module.ENV_MOTOR, "patchright")
    monkeypatch.setitem(sys.modules, "patchright", None)
    monkeypatch.setitem(sys.modules, "patchright.sync_api", None)

    with pytest.raises(BankScrapeError) as error:
        scraper_module.default_session_factory(_config(tmp_path))

    assert error.value.codigo == "portal_no_disponible"
    assert "patchright" in error.value.mensaje


def test_la_huella_de_login_dice_que_motor_se_uso(monkeypatch: pytest.MonkeyPatch) -> None:
    from motoshop_api.erp.bankreconciliation.scraper import PlaywrightPortalSession

    monkeypatch.setattr(scraper_module.time, "sleep", lambda _s: None)
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=_PaginaLogin(),
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
        motor="patchright",
    )

    sesion.escribir_credenciales("usuario1", "1234")

    assert sesion.ultimo_tiempos_auth["motor"] == "patchright"


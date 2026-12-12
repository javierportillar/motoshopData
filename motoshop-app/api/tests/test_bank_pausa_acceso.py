"""Pausa persistente de logins y reintentos que nunca reenvían credenciales.

Bancolombia responde "Debes esperar para volver a intentarlo" cuando ve
demasiados accesos. Estas pruebas fijan las reglas que evitan provocarlo:

* un job envía usuario y clave **una sola vez**;
* si el login entró y falló la navegación, el reintento reutiliza la sesión;
* el aviso del banco, o dos logins fallidos seguidos, pausan los accesos con
  un archivo que sobrevive a reinicios;
* con la pausa activa no se abre el navegador.

Todo offline: dobles de sesión, sin red ni navegador.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from motoshop_api.erp.bankreconciliation.jobs import EstadoJob, FakeVerificationJobStore
from motoshop_api.erp.bankreconciliation.node_config import NodeConfig
from motoshop_api.erp.bankreconciliation.pausa_acceso import (
    CODIGO_ACCESO_EN_PAUSA,
    ENV_FALLOS_PARA_PAUSA,
    ENV_PAUSA_BASE_MIN,
    ENV_PAUSA_MAX_MIN,
    PausaDeAcceso,
)
from motoshop_api.erp.bankreconciliation.scraper import (
    CODIGO_BANCO_PIDE_ESPERAR,
    BankScrapeError,
    BankScraper,
)
from motoshop_api.erp.bankreconciliation.store import FakeBankStore
from motoshop_api.erp.bankreconciliation.warm_session import cerrar_todas_sesiones_tibias
from motoshop_api.erp.bankreconciliation.worker import BankVerificationWorker, olvidar_cache_scrape
from tests.test_bank_warm_session import (
    _config,
    _EstadoCompartido,
    _SesionTibiaFalsa,
    _VaultPrueba,
)

VALOR = Decimal("40000.00")


@pytest.fixture(autouse=True)
def _aislado(monkeypatch: pytest.MonkeyPatch):
    for nombre in (ENV_PAUSA_BASE_MIN, ENV_PAUSA_MAX_MIN, ENV_FALLOS_PARA_PAUSA):
        monkeypatch.delenv(nombre, raising=False)
    cerrar_todas_sesiones_tibias()
    olvidar_cache_scrape()
    yield
    cerrar_todas_sesiones_tibias()
    olvidar_cache_scrape()


class _Reloj:
    """Reloj controlable: `avanzar(minutos=...)` mueve el tiempo."""

    def __init__(self) -> None:
        self.ahora = datetime.datetime(2026, 12, 11, 15, 0, 0)

    def __call__(self) -> datetime.datetime:
        return self.ahora

    def avanzar(self, **delta: float) -> None:
        self.ahora += datetime.timedelta(**delta)


class _RelojDeCorridas:
    """Reloj del turno de sesión: cada lectura avanza 40 s (cumple el intervalo)."""

    def __init__(self) -> None:
        self._n = 0

    def __call__(self) -> datetime.datetime:
        self._n += 1
        return datetime.datetime(2026, 10, 21, 12, 0, 0) + datetime.timedelta(seconds=40 * self._n)


def _minutos_de_pausa(pausa: PausaDeAcceso, reloj: _Reloj) -> float:
    estado = pausa.estado()
    assert estado.activa and estado.hasta is not None
    return (estado.hasta - reloj()).total_seconds() / 60


# --- La pausa en sí ---


def test_dos_logins_fallidos_seguidos_activan_una_pausa_de_15_minutos(tmp_path: Path) -> None:
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)

    assert not pausa.login_fallido("portal_no_disponible").activa
    estado = pausa.login_fallido("portal_no_disponible")

    assert estado.activa
    assert _minutos_de_pausa(pausa, reloj) == 15


def test_el_aviso_del_banco_pausa_en_el_primer_fallo_y_escala_hasta_el_maximo(
    tmp_path: Path,
) -> None:
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)

    duraciones = []
    for _ in range(5):
        pausa.login_fallido(CODIGO_BANCO_PIDE_ESPERAR)
        duraciones.append(_minutos_de_pausa(pausa, reloj))
        reloj.avanzar(minutes=duraciones[-1] + 1)  # vence: se permite UN intento

    assert duraciones == [15, 30, 60, 120, 120]


def test_tras_vencer_la_pausa_un_solo_fallo_la_reactiva(tmp_path: Path) -> None:
    """Semi-apertura: al vencer se permite un intento; si falla, vuelve la pausa."""
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)
    pausa.login_fallido("portal_no_disponible")
    pausa.login_fallido("portal_no_disponible")
    reloj.avanzar(minutes=16)
    assert not pausa.estado().activa

    pausa.login_fallido("portal_no_disponible")

    assert _minutos_de_pausa(pausa, reloj) == 30


def test_credenciales_rechazadas_pausan_al_maximo(tmp_path: Path) -> None:
    """Tres claves erradas bloquean el usuario 24 h: no se arriesga un segundo intento."""
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)

    pausa.login_fallido("credencial_invalida")

    assert _minutos_de_pausa(pausa, reloj) == 120


def test_un_login_confirmado_reinicia_fallos_nivel_y_pausa(tmp_path: Path) -> None:
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)
    pausa.login_fallido(CODIGO_BANCO_PIDE_ESPERAR)
    reloj.avanzar(minutes=16)

    pausa.login_confirmado()
    estado = pausa.estado()

    assert not estado.activa
    assert estado.nivel == 0
    assert estado.fallos_consecutivos == 0


def test_la_pausa_sobrevive_a_un_reinicio_de_la_api(tmp_path: Path) -> None:
    reloj = _Reloj()
    PausaDeAcceso(tmp_path, "masvital", reloj=reloj).login_fallido(CODIGO_BANCO_PIDE_ESPERAR)

    otra_instancia = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)

    assert otra_instancia.estado().activa
    assert otra_instancia.estado().motivo == CODIGO_BANCO_PIDE_ESPERAR
    assert not PausaDeAcceso(tmp_path, "motoshop", reloj=reloj).estado().activa


def test_liberar_quita_la_pausa_y_lo_deja_en_el_registro(tmp_path: Path) -> None:
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)
    pausa.login_fallido(CODIGO_BANCO_PIDE_ESPERAR)

    pausa.liberar(por="javier")
    resumen = pausa.resumen()

    assert not pausa.estado().activa
    assert resumen["eventos_hoy"]["pausa_liberada"] == 1
    assert resumen["ultimos_eventos"][0]["por"] == "javier"


def test_la_duracion_base_y_el_umbral_se_configuran_por_entorno(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_PAUSA_BASE_MIN, "10")
    monkeypatch.setenv(ENV_FALLOS_PARA_PAUSA, "3")
    reloj = _Reloj()
    pausa = PausaDeAcceso(tmp_path, "masvital", reloj=reloj)

    pausa.login_fallido("portal_no_disponible")
    pausa.login_fallido("portal_no_disponible")
    assert not pausa.estado().activa
    pausa.login_fallido("portal_no_disponible")

    assert _minutos_de_pausa(pausa, reloj) == 10


# --- El scraper ---


class _SesionClicExpira(_SesionTibiaFalsa):
    """El clic en "Ingresar" expira: el banco pudo haber recibido el login."""

    def enviar_login(self) -> None:
        raise BankScrapeError("portal_no_disponible", "el portal no respondió: timeout")


class _SesionBancoPideEsperar(_SesionTibiaFalsa):
    """Tras enviar el login, el banco redirige a su página de enfriamiento."""

    def enviar_login(self) -> None:
        self._url = "https://svpersonas.apps.bancolombia.com/error-page"

    def texto_visible(self) -> str:
        if self._url.endswith("/error-page"):
            return "Lo sentimos. Debes esperar para volver a intentarlo."
        return super().texto_visible()


def _scraper(
    tmp_path: Path,
    estado: _EstadoCompartido,
    sesion: type[_SesionTibiaFalsa],
    *,
    reloj_pausa: _Reloj,
    warm: bool = False,
    reloj_corridas: _RelojDeCorridas | None = None,
) -> BankScraper:
    return BankScraper(
        session_factory=lambda _cfg: sesion(estado),
        vault=_VaultPrueba(),
        reloj=reloj_corridas or _RelojDeCorridas(),
        warm_session=warm,
        reloj_pausa=reloj_pausa,
    )


def test_un_fallo_despues_de_enviar_el_login_no_es_reintento_seguro(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    scraper = _scraper(tmp_path, estado, _SesionClicExpira, reloj_pausa=_Reloj())

    with pytest.raises(BankScrapeError) as error:
        scraper.scrape(config)

    assert error.value.codigo == "portal_no_disponible"
    assert error.value.reintento_seguro is False
    acceso = (scraper.ultima_traza or {}).get("acceso") or {}
    assert acceso["login_enviado"] is True
    assert acceso["login_confirmado"] is False


def test_con_la_pausa_activa_no_se_abre_el_navegador(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    reloj = _Reloj()
    PausaDeAcceso(config.profile_dir, config.tenant, reloj=reloj).login_fallido(
        CODIGO_BANCO_PIDE_ESPERAR
    )
    scraper = _scraper(tmp_path, estado, _SesionTibiaFalsa, reloj_pausa=reloj)

    with pytest.raises(BankScrapeError) as error:
        scraper.scrape(config)

    assert error.value.codigo == CODIGO_ACCESO_EN_PAUSA
    assert estado.aperturas == 0
    assert estado.logins == 0


def test_el_aviso_del_banco_pausa_y_la_siguiente_consulta_no_entra(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    reloj = _Reloj()
    corridas = _RelojDeCorridas()

    with pytest.raises(BankScrapeError) as primero:
        _scraper(
            tmp_path, estado, _SesionBancoPideEsperar, reloj_pausa=reloj, reloj_corridas=corridas
        ).scrape(config)
    assert primero.value.codigo == CODIGO_BANCO_PIDE_ESPERAR

    # Otro job (otro scraper, como tras un reinicio): ni abre el navegador.
    reloj.avanzar(minutes=5)
    with pytest.raises(BankScrapeError) as segundo:
        _scraper(
            tmp_path, estado, _SesionBancoPideEsperar, reloj_pausa=reloj, reloj_corridas=corridas
        ).scrape(config)

    assert segundo.value.codigo == CODIGO_ACCESO_EN_PAUSA
    assert estado.aperturas == 1
    assert estado.logins == 1


def test_el_mismo_scraper_no_reenvia_credenciales_tras_un_login_fallido(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    scraper = _scraper(tmp_path, estado, _SesionClicExpira, reloj_pausa=_Reloj())

    with pytest.raises(BankScrapeError):
        scraper.scrape(config)
    with pytest.raises(BankScrapeError) as segundo:
        scraper.scrape(config)

    assert segundo.value.reintento_seguro is False
    assert estado.logins == 1
    assert estado.aperturas == 1


# --- El worker ---


def _worker(
    config: NodeConfig, scraper: BankScraper, esperas: list[float]
) -> tuple[BankVerificationWorker, FakeVerificationJobStore]:
    jobs = FakeVerificationJobStore()
    worker = BankVerificationWorker(
        jobs=jobs,
        config=config,
        store=FakeBankStore(),
        scraper_factory=lambda _pedir: scraper,
        esperar=esperas.append,
        facturas=lambda _fid: None,
        nodo="pc-prueba",
    )
    return worker, jobs


def test_el_worker_no_reintenta_si_ya_se_enviaron_credenciales(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    esperas: list[float] = []
    scraper = _scraper(tmp_path, estado, _SesionClicExpira, reloj_pausa=_Reloj())
    worker, jobs = _worker(config, scraper, esperas)
    job = jobs.create_job(config.tenant, "FVP-1", VALOR)

    worker.run_once(job)

    guardado = jobs.get_job(config.tenant, job.job_id)
    assert guardado is not None
    assert guardado.estado == EstadoJob.FALLIDO
    assert guardado.error_codigo == "portal_no_disponible"
    assert esperas == []
    assert estado.logins == 1


class _SesionCuentaFallaUnaVez(_SesionTibiaFalsa):
    """El login entra, pero abrir la cuenta expira la primera vez (navegación)."""

    fallos_restantes = 1

    def abrir_cuenta(self, _etiqueta: str) -> None:
        if _SesionCuentaFallaUnaVez.fallos_restantes > 0:
            _SesionCuentaFallaUnaVez.fallos_restantes -= 1
            raise BankScrapeError("portal_no_disponible", "el portal no respondió: timeout")


def test_el_reintento_reutiliza_la_sesion_autenticada_sin_otro_login(tmp_path: Path) -> None:
    _SesionCuentaFallaUnaVez.fallos_restantes = 1
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    esperas: list[float] = []
    scraper = _scraper(
        tmp_path, estado, _SesionCuentaFallaUnaVez, reloj_pausa=_Reloj(), warm=True
    )
    worker, jobs = _worker(config, scraper, esperas)
    job = jobs.create_job(config.tenant, "FVP-1", VALOR)

    worker.run_once(job)

    guardado = jobs.get_job(config.tenant, job.job_id)
    assert guardado is not None
    assert guardado.estado == EstadoJob.RESUELTO
    assert len(esperas) == 1
    assert estado.logins == 1
    assert estado.aperturas == 1
    diagnostico = (guardado.resultado or {}).get("diagnostico") or {}
    previo = (diagnostico.get("intentos_previos") or [{}])[0]
    assert previo["acceso"]["sesion_conservada"] is True
    assert previo["acceso"]["reintento_seguro"] is True


class _SesionAutenticacionFallaUnaVez(_SesionTibiaFalsa):
    """La pantalla de login no carga la primera vez: no se envió nada al banco."""

    fallos_restantes = 1

    def ir_a_autenticacion(self) -> None:
        if _SesionAutenticacionFallaUnaVez.fallos_restantes > 0:
            _SesionAutenticacionFallaUnaVez.fallos_restantes -= 1
            raise BankScrapeError("portal_no_disponible", "el portal no respondió: timeout")
        super().ir_a_autenticacion()


def test_un_fallo_antes_de_enviar_credenciales_si_se_reintenta(tmp_path: Path) -> None:
    _SesionAutenticacionFallaUnaVez.fallos_restantes = 1
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    esperas: list[float] = []
    scraper = _scraper(tmp_path, estado, _SesionAutenticacionFallaUnaVez, reloj_pausa=_Reloj())
    worker, jobs = _worker(config, scraper, esperas)
    job = jobs.create_job(config.tenant, "FVP-1", VALOR)

    worker.run_once(job)

    guardado = jobs.get_job(config.tenant, job.job_id)
    assert guardado is not None
    assert guardado.estado == EstadoJob.RESUELTO
    assert len(esperas) == 1
    assert estado.logins == 1


def test_dos_jobs_con_login_fallido_pausan_el_tercero_sin_abrir_el_navegador(
    tmp_path: Path,
) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    reloj = _Reloj()
    corridas = _RelojDeCorridas()
    codigos = []
    for _ in range(3):
        scraper = _scraper(
            tmp_path, estado, _SesionClicExpira, reloj_pausa=reloj, reloj_corridas=corridas
        )
        worker, jobs = _worker(config, scraper, [])
        job = jobs.create_job(config.tenant, "FVP-1", VALOR)
        worker.run_once(job)
        guardado = jobs.get_job(config.tenant, job.job_id)
        assert guardado is not None
        codigos.append(guardado.error_codigo)
        reloj.avanzar(minutes=1)

    assert codigos == ["portal_no_disponible", "portal_no_disponible", CODIGO_ACCESO_EN_PAUSA]
    assert estado.logins == 2
    assert estado.aperturas == 2


def test_el_registro_de_logins_no_guarda_secretos(tmp_path: Path) -> None:
    estado = _EstadoCompartido()
    config = _config(tmp_path)
    reloj = _Reloj()
    _scraper(tmp_path, estado, _SesionTibiaFalsa, reloj_pausa=reloj).scrape(config)

    resumen = PausaDeAcceso(config.profile_dir, config.tenant, reloj=reloj).resumen()
    contenido = "".join(p.read_text(encoding="utf-8") for p in config.profile_dir.glob(".banco-*"))

    assert resumen["eventos_hoy"] == {"login_enviado": 1, "login_confirmado": 1}
    assert "usuario_prueba" not in contenido
    assert "clave_prueba" not in contenido


# --- Endpoints: diagnóstico con la pausa y liberación manual ---


def _app_con_nodo(config: NodeConfig, *, rol: str):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from motoshop_api.auth.jwt import create_access_token
    from motoshop_api.auth.module_access import require_route_module
    from motoshop_api.auth.tenant_dep import get_tenant
    from motoshop_api.auth.users import User, _users_cache
    from motoshop_api.erp.bankreconciliation.router import get_node_config
    from motoshop_api.erp.bankreconciliation.router import router as bank_router
    from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

    tenant = Tenant(
        id=config.tenant,
        nombre="MasVital",
        r2_object_key="masvital_gold.duckdb",
        local_db_path="/tmp/masvital_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache[config.tenant] = tenant
    _users_cache["operador"] = User(
        username="operador",
        hashed_password="x",
        email="operador@example.com",
        role=rol,
        tenants_allowed=[config.tenant],
        allowed_modules=["erp-cash"],
        source="supabase",
    )
    app = FastAPI()
    app.include_router(bank_router, prefix="/api", dependencies=[Depends(require_route_module)])
    app.dependency_overrides[get_tenant] = lambda: config.tenant
    app.dependency_overrides[get_node_config] = lambda: config
    token = create_access_token("operador", rol, [config.tenant])
    headers = {"Authorization": f"Bearer {token}", "X-Tenant": config.tenant}
    return TestClient(app), headers


@pytest.fixture
def _caches_limpios():
    from motoshop_api.auth.users import _users_cache
    from motoshop_api.tenants import _tenants_cache

    _tenants_cache.clear()
    _users_cache.clear()
    yield
    _tenants_cache.clear()
    _users_cache.clear()


def test_el_diagnostico_muestra_la_pausa_y_los_logins_de_hoy(
    tmp_path: Path, _caches_limpios: None
) -> None:
    config = _config(tmp_path)
    pausa = PausaDeAcceso(config.profile_dir, config.tenant)
    pausa.registrar("login_enviado")
    pausa.login_fallido(CODIGO_BANCO_PIDE_ESPERAR)
    client, headers = _app_con_nodo(config, rol="vendedor")

    resp = client.get("/api/erp/bank/diagnostico", headers=headers)

    assert resp.status_code == 200
    acceso = resp.json()["acceso"]
    assert acceso["pausa"]["activa"] is True
    assert acceso["pausa"]["motivo"] == CODIGO_BANCO_PIDE_ESPERAR
    assert acceso["eventos_hoy"]["login_enviado"] == 1
    assert acceso["eventos_hoy"]["pausa_activada"] == 1
    assert resp.json()["motor"]["efectivo"] in {"playwright", "patchright"}


def test_un_gerente_libera_la_pausa_y_un_vendedor_no(
    tmp_path: Path, _caches_limpios: None
) -> None:
    config = _config(tmp_path)
    PausaDeAcceso(config.profile_dir, config.tenant).login_fallido(CODIGO_BANCO_PIDE_ESPERAR)

    vendedor, headers_v = _app_con_nodo(config, rol="vendedor")
    assert vendedor.post("/api/erp/bank/pausa/liberar", headers=headers_v).status_code == 403
    assert PausaDeAcceso(config.profile_dir, config.tenant).estado().activa

    gerente, headers_g = _app_con_nodo(config, rol="gerente")
    resp = gerente.post("/api/erp/bank/pausa/liberar", headers=headers_g)

    assert resp.status_code == 200
    assert resp.json()["pausa"]["activa"] is False
    assert not PausaDeAcceso(config.profile_dir, config.tenant).estado().activa


class _SesionConVentana(_SesionTibiaFalsa):
    eventos: list[str] = []

    def mostrar_ventana(self) -> None:
        self.eventos.append("mostrar")

    def ocultar_ventana(self) -> None:
        self.eventos.append("ocultar")

    def ir_a_autenticacion(self) -> None:
        self.eventos.append("autenticacion")
        super().ir_a_autenticacion()

    def enviar_login(self) -> None:
        self.eventos.append("enviar_login")
        super().enviar_login()


def test_el_login_no_muestra_la_ventana_por_defecto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El scraper trabaja por debajo: la ventana nunca tapa la caja."""
    monkeypatch.delenv("BANK_VENTANA_LOGIN", raising=False)
    _SesionConVentana.eventos = []
    estado = _EstadoCompartido()
    scraper = _scraper(tmp_path, estado, _SesionConVentana, reloj_pausa=_Reloj())

    scraper.scrape(_config(tmp_path))

    assert "mostrar" not in _SesionConVentana.eventos
    assert _SesionConVentana.eventos[:3] == ["autenticacion", "enviar_login", "ocultar"]


def test_con_bank_ventana_login_visible_el_login_se_hace_en_pantalla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modo diagnóstico: login en pantalla y la ventana se esconde al entrar."""
    monkeypatch.setenv("BANK_VENTANA_LOGIN", "visible")
    _SesionConVentana.eventos = []
    estado = _EstadoCompartido()
    scraper = _scraper(tmp_path, estado, _SesionConVentana, reloj_pausa=_Reloj())

    scraper.scrape(_config(tmp_path))

    assert _SesionConVentana.eventos[:4] == [
        "mostrar",
        "autenticacion",
        "enviar_login",
        "ocultar",
    ]


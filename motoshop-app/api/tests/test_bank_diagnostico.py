"""Tests de observabilidad, sanitizacion y endpoint `/api/erp/bank/diagnostico`."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.bankreconciliation.diagnostico import (
    CorridaDiagnostico,
    capturar_snapshot_dom,
    limpiar_diagnosticos,
    obtener_diagnostico,
    registrar_corrida,
    sanitizar_texto_error,
    sanitizar_url_path,
)
from motoshop_api.erp.bankreconciliation.jobs import EstadoJob, FakeVerificationJobStore
from motoshop_api.erp.bankreconciliation.node_config import NodeConfig, load_node_config
from motoshop_api.erp.bankreconciliation.router import router as bank_router
from motoshop_api.erp.bankreconciliation.scraper import (
    BankScrapeError,
    BankScraper,
    PlaywrightPortalSession,
)
from motoshop_api.erp.bankreconciliation.store import FakeBankStore
from motoshop_api.erp.bankreconciliation.vault import Entry
from motoshop_api.erp.bankreconciliation.worker import BankVerificationWorker
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

TENANT_ID = "motoshop"
OTRO_TENANT_ID = "masvital"


@pytest.fixture(autouse=True)
def _limpiar_estado():
    limpiar_diagnosticos()
    _tenants_cache.clear()
    _users_cache.clear()

    tenant = Tenant(
        id=TENANT_ID,
        nombre="MotoShop",
        r2_object_key="motoshop_gold.duckdb",
        local_db_path="/tmp/motoshop_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache[TENANT_ID] = tenant

    user = User(
        username="admin",
        hashed_password="x",
        email="admin@example.com",
        role="admin",
        tenants_allowed=[TENANT_ID],
        allowed_modules=["erp-cash"],
        source="supabase",
    )
    _users_cache["admin"] = user
    yield
    limpiar_diagnosticos()
    _tenants_cache.clear()
    _users_cache.clear()


def _config_nodo(tmp_path: Path, tenant: str = TENANT_ID) -> NodeConfig:
    perfil = tmp_path / f"perfil_{tenant}"
    perfil.mkdir(parents=True, exist_ok=True)
    return load_node_config(
        {
            "BANK_SCRAPER_ENABLED": "true",
            "BANK_TENANT": tenant,
            "BANK_ACCOUNT_LABEL": "Cuenta Corriente",
            "BANK_CREDENTIAL_ENTRY": f"portal_{tenant}",
            "BANK_PROFILE_DIR": str(perfil),
            "BANK_WINDOW_START": "2026-12-07",
            "BANK_WINDOW_END": "2026-12-07",
            "BANK_MIN_INTERVAL_SECONDS": "0",
        }
    )


class _VaultFalso:
    def __init__(self, username: str, password: str) -> None:
        self._entrada = Entry(
            username=username,
            password=password,
            updated_at=datetime(2026, 12, 7, 10, 0, 0),
        )

    def get_entry(self, nombre: str) -> Entry:
        return self._entrada


class _LocatorFalso:
    def __init__(self, *, count: int = 1, text: str = "Iniciar sesión", disabled: bool = False) -> None:
        self._count = count
        self._text = text
        self._disabled = disabled

    @property
    def first(self) -> _LocatorFalso:
        return self

    def nth(self, idx: int) -> _LocatorFalso:
        return self

    def count(self) -> int:
        return self._count

    def is_visible(self) -> bool:
        return self._count > 0

    def is_disabled(self) -> bool:
        return self._disabled

    def inner_text(self) -> str:
        return self._text


class _PageDomFalsa:
    url = "https://svpersonas.apps.bancolombia.com/autenticacion?token=secreto123&usuario=miuser"

    def title(self) -> str:
        return "Bancolombia Sucursal Virtual"

    def locator(self, css: str) -> Any:
        if css == "button":
            return _LocatorFalso(count=1, text="Iniciar sesión", disabled=True)
        return _LocatorFalso(count=0)


class _SessionConFalloEnLogin:
    def __init__(self) -> None:
        self._pagina = _PageDomFalsa()
        self.ultima_estrategia = "css(count=1)"

    def ir_a_autenticacion(self) -> None:
        pass

    def escribir_credenciales(self, usuario: str, clave: str) -> None:
        pass

    def esperar_boton_login_habilitado(self, timeout_s: float = 2.5) -> bool:
        return False

    def enviar_formulario(self) -> None:
        raise BankScrapeError(
            "portal_no_disponible",
            "Timeout 30000ms exceeded clicking button para usuario=UsuarioSecreto99 password=ClaveUltra99",
        )

    def cerrar(self) -> None:
        pass


def test_sanitizacion_oculta_secretos_y_query_params() -> None:
    assert (
        sanitizar_url_path("https://svpersonas.apps.bancolombia.com/autenticacion?token=abc&code=123")
        == "/autenticacion"
    )
    mensaje = sanitizar_texto_error(
        "Error con UsuarioSecreto99 y ClaveUltra99 token=jwt_largo_123 cuenta 1234567890",
        ("UsuarioSecreto99", "ClaveUltra99"),
    )
    assert "UsuarioSecreto99" not in mensaje
    assert "ClaveUltra99" not in mensaje
    assert "jwt_largo_123" not in mensaje
    assert "1234567890" not in mensaje

    dom = capturar_snapshot_dom(_PageDomFalsa())
    assert dom["url_path"] == "/autenticacion"
    assert "secreto123" not in json.dumps(dom)
    assert dom["botones"] == [{"text": "Iniciar sesión", "visible": True, "disabled": True}]


def test_scraper_registra_traza_y_dom_al_fallar_sin_filtrar_credenciales(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    config = _config_nodo(tmp_path)
    scraper = BankScraper(
        session_factory=lambda _cfg: _SessionConFalloEnLogin(),
        vault=_VaultFalso("UsuarioSecreto99", "ClaveUltra99"),
    )

    with pytest.raises(BankScrapeError) as exc_info:
        scraper.scrape(config)

    assert exc_info.value.codigo == "portal_no_disponible"
    traza = scraper.ultima_traza
    assert traza is not None
    assert traza["estado"] == "fallido"
    assert traza["dom_snapshot"]["url_path"] == "/autenticacion"
    assert traza["dom_snapshot"]["botones"][0]["disabled"] is True
    serializado = json.dumps(traza)
    assert "UsuarioSecreto99" not in serializado
    assert "ClaveUltra99" not in serializado
    assert "FALLO en paso=" in caplog.text


def test_worker_guarda_diagnostico_en_job_fallido_y_en_endpoint(tmp_path: Path) -> None:
    config = _config_nodo(tmp_path)
    jobs = FakeVerificationJobStore()
    store = FakeBankStore()
    job = jobs.create_job(TENANT_ID, "FAC-1", Decimal("50000"))

    ahora = [datetime(2026, 12, 7, 12, 0)]

    def _avanzar(segundos: float) -> None:
        ahora[0] = ahora[0] + timedelta(seconds=segundos)

    worker = BankVerificationWorker(
        jobs=jobs,
        config=config,
        store=store,
        scraper_factory=lambda _pedir: BankScraper(
            session_factory=lambda _cfg: _SessionConFalloEnLogin(),
            vault=_VaultFalso("UsuarioSecreto99", "ClaveUltra99"),
            reloj=lambda: ahora[0],
        ),
        reloj=lambda: ahora[0],
        esperar=_avanzar,
    )
    worker.run_once(job)

    actualizado = jobs.get_job(TENANT_ID, job.job_id)
    assert actualizado is not None
    assert actualizado.estado == EstadoJob.FALLIDO
    assert actualizado.resultado is not None
    diag = actualizado.resultado["diagnostico"]
    assert diag["job_id"] == job.job_id
    assert diag["dom_snapshot"]["botones"][0]["disabled"] is True

    # Aislamiento multi-tenant en el buffer en memoria
    registrar_corrida(
        OTRO_TENANT_ID,
        CorridaDiagnostico(tenant=OTRO_TENANT_ID, job_id="otro-job").finalizar(estado="ok"),
    )

    app = FastAPI()
    app.include_router(
        bank_router,
        prefix="/api",
        dependencies=[Depends(require_route_module)],
    )
    app.dependency_overrides[get_tenant] = lambda: TENANT_ID
    token = create_access_token("admin", "admin", [TENANT_ID])
    client = TestClient(app)
    resp = client.get(
        "/api/erp/bank/diagnostico",
        headers={"Authorization": f"Bearer {token}", "X-Tenant": TENANT_ID},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["tenant"] == TENANT_ID
    assert all(c["tenant"] == TENANT_ID for c in body["ultimas_corridas"])
    assert body["ultimas_corridas"][0]["job_id"] == job.job_id
    assert body["resumen_tiempos"]


def test_hay_codigo_otp_no_confunde_banner_informativo_y_enviar_login_no_toca_otp() -> None:
    from motoshop_api.erp.bankreconciliation.portal_pages import CONTRATO_PORTAAL

    assert CONTRATO_PORTAAL.otp_codigo.etiqueta is None

    class _LocatorBanner:
        def __init__(self, *, tag: str, count: int = 1) -> None:
            self._tag = tag
            self._count = count
            self.clicks = 0

        @property
        def first(self) -> _LocatorBanner:
            return self

        def count(self) -> int:
            return self._count

        def is_visible(self) -> bool:
            return self._count > 0

        def is_enabled(self) -> bool:
            return self._count > 0

        def evaluate(self, _script: str) -> Any:
            return self._tag in ("INPUT", "TEXTAREA")

        def click(self, **_kwargs: object) -> None:
            self.clicks += 1

    class _PaginaConBanner:
        def __init__(self) -> None:
            self.login_btn = _LocatorBanner(tag="BUTTON", count=1)
            self.otp_btn = _LocatorBanner(tag="BUTTON", count=0)
            self.otp_field = _LocatorBanner(tag="ARTICLE", count=1)

        def get_by_text(self, texto: str, **_kwargs: object) -> _LocatorBanner:
            if texto == "Iniciar sesión":
                return self.login_btn
            return _LocatorBanner(tag="BUTTON", count=0)

        def get_by_role(self, *_args: object, **_kwargs: object) -> _LocatorBanner:
            return _LocatorBanner(tag="BUTTON", count=0)

        def locator(self, css: str) -> _LocatorBanner:
            if "login-button" in css:
                return self.login_btn
            if "Verificar" in css:
                return self.otp_btn
            return self.otp_field

    pagina = _PaginaConBanner()
    sesion = PlaywrightPortalSession(
        gestor=None,
        contexto=None,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url="https://svpersonas.apps.bancolombia.com",
    )

    assert sesion.hay_codigo_otp() is False
    sesion.enviar_login()
    assert pagina.login_btn.clicks == 1
    assert pagina.otp_btn.clicks == 0

    pagina.otp_field = _LocatorBanner(tag="INPUT", count=1)
    assert sesion.hay_codigo_otp() is True


def test_snapshot_dom_prioriza_botones_visibles_sobre_ocultos() -> None:
    class _Item:
        def __init__(self, text: str, visible: bool) -> None:
            self._text = text
            self._visible = visible

        def is_visible(self) -> bool:
            return self._visible

        def is_disabled(self) -> bool:
            return False

        def inner_text(self) -> str:
            return self._text

    class _Buttons:
        def __init__(self, items: list[_Item]) -> None:
            self._items = items

        def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _Item:
            return self._items[idx]

    class _PageMuchosOcultos:
        url = "https://svpersonas.apps.bancolombia.com/autenticacion"

        def title(self) -> str:
            return "Bancolombia"

        def locator(self, css: str) -> Any:
            if css == "button":
                ocultos = [_Item(f"oculto-{i}", False) for i in range(12)]
                ocultos.append(_Item("Iniciar sesión", True))
                return _Buttons(ocultos)
            return _Buttons([_Item("No pudimos cargar tus productos", True)])

    snap = capturar_snapshot_dom(_PageMuchosOcultos())
    assert snap["botones"][0] == {
        "text": "Iniciar sesión",
        "visible": True,
        "disabled": False,
    }
    assert snap["alertas"] == ["No pudimos cargar tus productos"]


def test_home_sin_tarjetas_reporta_portal_no_disponible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motoshop_api.erp.bankreconciliation import scraper as scraper_mod

    config = _config_nodo(tmp_path)
    scraper = BankScraper(vault=_VaultFalso("u", "p"))

    class _SessionHomeVacio:
        def tarjetas_de_cuenta(self) -> list[str]:
            return []

        def responder_inactividad(self) -> bool:
            return False

    monkeypatch.setattr(scraper_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        scraper,
        "_esperar_cuentas",
        lambda _s, _c, timeout=0.0: [],
    )

    with pytest.raises(BankScrapeError) as exc_info:
        scraper._abrir_cuenta(_SessionHomeVacio(), config)  # type: ignore[arg-type]

    assert exc_info.value.codigo == "portal_no_disponible"


def test_esta_habilitado_pasa_timeout_acotado_y_tolera_fakes() -> None:
    llamadas: list[int | None] = []

    class _ConTimeout:
        def is_enabled(self, *, timeout: int | None = None) -> bool:
            llamadas.append(timeout)
            return True

    class _SinTimeout:
        def is_enabled(self) -> bool:
            llamadas.append(-1)
            return False

    assert PlaywrightPortalSession._esta_habilitado(_ConTimeout(), 400) is True
    assert PlaywrightPortalSession._esta_habilitado(_SinTimeout(), 400) is False
    assert llamadas == [400, -1]

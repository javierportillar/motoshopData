"""Margen en Ventas por rol: el admin decide si Gerencia y vendedores lo ven.

- Sin nada guardado todos lo siguen viendo (como antes del ajuste).
- A quien no lo ve, el servidor le manda las cifras de costo y ganancia en
  null: no basta con esconder las tarjetas en el navegador.
- Si Supabase no responde se sigue aplicando lo último que se configuró.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.middleware.etag import ETagMiddleware
from motoshop_api.users import ajustes_roles
from motoshop_api.users.ajustes_roles import (
    AjustesDeRol,
    AjustesRoles,
    ErrorAjustes,
    MargenPorRolMiddleware,
    ServicioAjustesRoles,
    ocultar_margen,
)


class AlmacenFalso:
    def __init__(self, datos: dict[str, Any] | None = None) -> None:
        self.datos = datos
        self.caido = False
        self.lecturas = 0

    def leer(self) -> dict[str, Any] | None:
        self.lecturas += 1
        if self.caido:
            raise ErrorAjustes("sin red")
        return self.datos

    def guardar(self, datos: dict[str, Any]) -> None:
        if self.caido:
            raise ErrorAjustes("sin red")
        self.datos = datos


class Reloj:
    def __init__(self) -> None:
        self.ahora = 0.0

    def __call__(self) -> float:
        return self.ahora


SIN_MARGEN_VENDEDOR = {"gerente": {"ve_margen": True}, "vendedor": {"ve_margen": False}}


# ─── Reglas ────────────────────────────────────────────────────


def test_sin_ajuste_todos_siguen_viendo_el_margen() -> None:
    ajustes = ServicioAjustesRoles(AlmacenFalso(None)).obtener()

    assert all(ajustes.ve_margen(rol) for rol in ("admin", "gerente", "vendedor"))


def test_el_admin_siempre_ve_el_margen() -> None:
    nadie = AjustesRoles(
        gerente=AjustesDeRol(ve_margen=False), vendedor=AjustesDeRol(ve_margen=False)
    )

    assert nadie.ve_margen("admin") is True
    assert nadie.ve_margen("gerente") is False
    assert nadie.ve_margen("vendedor") is False
    # Un rol desconocido no ve más que el más restringido.
    assert nadie.ve_margen("cajero-nuevo") is False


def test_lo_guardado_se_aplica_de_inmediato_y_los_demas_lo_leen_al_vencer_la_cache(
    tmp_path: Path,
) -> None:
    almacen, reloj = AlmacenFalso(None), Reloj()
    este = ServicioAjustesRoles(almacen, tmp_path / "copia.json", reloj=reloj)
    otro_nodo = ServicioAjustesRoles(almacen, reloj=reloj)
    assert otro_nodo.obtener().ve_margen("vendedor") is True

    este.guardar(AjustesRoles.model_validate(SIN_MARGEN_VENDEDOR))

    assert este.obtener().ve_margen("vendedor") is False
    assert otro_nodo.obtener().ve_margen("vendedor") is True  # todavía en caché
    reloj.ahora += ajustes_roles.CACHE_S + 1
    assert otro_nodo.obtener().ve_margen("vendedor") is False


def test_con_supabase_caido_se_sigue_aplicando_lo_ultimo_configurado(tmp_path: Path) -> None:
    almacen, reloj = AlmacenFalso(SIN_MARGEN_VENDEDOR), Reloj()
    copia = tmp_path / "copia.json"
    ServicioAjustesRoles(almacen, copia, reloj=reloj).obtener()

    almacen.caido = True
    # Un proceso recién reiniciado (sin memoria) usa la copia en disco.
    reiniciado = ServicioAjustesRoles(almacen, copia, reloj=reloj)

    assert reiniciado.obtener().ve_margen("vendedor") is False


def test_guardar_sin_supabase_falla_y_no_cambia_nada() -> None:
    almacen = AlmacenFalso(None)
    servicio = ServicioAjustesRoles(almacen)
    almacen.caido = True

    with pytest.raises(ErrorAjustes):
        servicio.guardar(AjustesRoles.model_validate(SIN_MARGEN_VENDEDOR))
    assert servicio.obtener().ve_margen("vendedor") is True


def test_oculta_costo_y_ganancia_a_cualquier_nivel() -> None:
    respuesta = {
        "total_ventas": 1000,
        "total_costo": 600,
        "total_ganancia": 400,
        "invoices": [
            {
                "total": 1000,
                "costo_total": 600,
                "ganancia": 400,
                "margen_pct": 40.0,
                "items": [{"valor_unitario": 500, "costo_unitario": 300, "costo_total": 600}],
            }
        ],
        "serie": [{"revenue": 1000, "margen": 400, "margen_pct": 40.0}],
        "mejor_mes": {"revenue": 1000, "margen": 400},
    }

    oculta = ocultar_margen(respuesta)

    assert oculta["total_ventas"] == 1000
    assert oculta["total_costo"] is None and oculta["total_ganancia"] is None
    factura = oculta["invoices"][0]
    assert (factura["total"], factura["costo_total"], factura["ganancia"]) == (1000, None, None)
    assert factura["items"][0] == {
        "valor_unitario": 500,
        "costo_unitario": None,
        "costo_total": None,
    }
    assert oculta["serie"][0] == {"revenue": 1000, "margen": None, "margen_pct": None}
    assert oculta["mejor_mes"]["margen"] is None


# ─── En las respuestas de Ventas ───────────────────────────────


def _usuario(username: str, role: str) -> dict[str, str]:
    _users_cache[username] = User(
        username=username, hashed_password="x", email=f"{username}@test.com", role=role,
        tenants_allowed=["masvital"], allowed_modules=["ventas-summary"], source="supabase",
    )
    return {"Authorization": f"Bearer {create_access_token(username, role, ['masvital'])}"}


@pytest.fixture
def servicio() -> ServicioAjustesRoles:
    return ServicioAjustesRoles(AlmacenFalso(SIN_MARGEN_VENDEDOR))


@pytest.fixture
def ventas(servicio: ServicioAjustesRoles):
    app = FastAPI()

    @app.get("/api/metrics/sales-month-detail")
    def mes() -> dict:
        return {"total_ventas": 1000, "margen_bruto": 400, "margen_porcentaje": 40.0}

    @app.get("/api/metrics/sales-summary-v2")
    def resumen() -> dict:
        return {"total_ventas": 1000, "margen": 400}

    app.add_middleware(MargenPorRolMiddleware, servicio=lambda: servicio)
    app.add_middleware(ETagMiddleware)
    yield TestClient(app)
    _users_cache.clear()


def test_el_vendedor_recibe_las_ventas_sin_costo_ni_ganancia(ventas: TestClient) -> None:
    r = ventas.get("/api/metrics/sales-month-detail", headers=_usuario("karo", "vendedor"))

    assert r.status_code == 200
    assert r.json() == {"total_ventas": 1000, "margen_bruto": None, "margen_porcentaje": None}
    assert int(r.headers["content-length"]) == len(r.content)


def test_gerencia_y_admin_ven_el_margen(ventas: TestClient) -> None:
    for usuario, rol in (("jenny", "gerente"), ("javier", "admin")):
        r = ventas.get("/api/metrics/sales-month-detail", headers=_usuario(usuario, rol))
        assert r.json()["margen_bruto"] == 400, rol


def test_una_caja_compartida_no_le_revalida_al_vendedor_la_copia_del_admin(
    ventas: TestClient,
) -> None:
    del_admin = ventas.get(
        "/api/metrics/sales-month-detail", headers=_usuario("javier", "admin")
    )

    r = ventas.get(
        "/api/metrics/sales-month-detail",
        headers={**_usuario("karo", "vendedor"), "If-None-Match": del_admin.headers["etag"]},
    )

    assert r.status_code == 200
    assert r.json()["margen_bruto"] is None


def test_solo_toca_los_endpoints_de_ventas_con_margen(ventas: TestClient) -> None:
    r = ventas.get("/api/metrics/sales-summary-v2", headers=_usuario("karo", "vendedor"))

    assert r.json()["margen"] == 400


def test_sin_token_no_toca_nada(ventas: TestClient) -> None:
    assert ventas.get("/api/metrics/sales-month-detail").json()["margen_bruto"] == 400


# ─── Endpoints del admin y /me ─────────────────────────────────


@pytest.fixture
def produccion(servicio: ServicioAjustesRoles, monkeypatch: pytest.MonkeyPatch):
    from motoshop_api.main import app

    monkeypatch.setattr(ajustes_roles, "_servicio", servicio)
    yield TestClient(app)
    _users_cache.clear()


def test_solo_el_admin_lee_y_cambia_los_ajustes(produccion: TestClient) -> None:
    karo = _usuario("karo", "vendedor")
    assert produccion.get("/api/admin/ajustes-roles", headers=karo).status_code == 403
    assert produccion.put("/api/admin/ajustes-roles", json={}, headers=karo).status_code == 403

    admin = _usuario("javier", "admin")
    r = produccion.put(
        "/api/admin/ajustes-roles",
        json={"gerente": {"ve_margen": False}, "vendedor": {"ve_margen": False}},
        headers=admin,
    )

    assert r.status_code == 200, r.text
    leido = produccion.get("/api/admin/ajustes-roles", headers=admin).json()
    assert leido == {"gerente": {"ve_margen": False}, "vendedor": {"ve_margen": False}}


def test_me_dice_si_el_usuario_ve_el_margen(produccion: TestClient) -> None:
    def ve(usuario: str, rol: str) -> bool:
        headers = {**_usuario(usuario, rol), "X-Tenant": "masvital"}
        r = produccion.get("/api/auth/me", headers=headers)
        assert r.status_code == 200, r.text
        return r.json()["ve_margen"]

    assert ve("karo", "vendedor") is False
    assert ve("jenny", "gerente") is True
    assert ve("javier", "admin") is True

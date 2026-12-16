"""Margen en Ventas por rol: el admin decide si Gerencia y vendedores lo ven.

- Sin nada guardado Gerencia lo ve y los vendedores no.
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
TODOS_LO_VEN = {"gerente": {"ve_margen": True}, "vendedor": {"ve_margen": True}}
NADIE_LO_VE = {"gerente": {"ve_margen": False}, "vendedor": {"ve_margen": False}}


# ─── Reglas ────────────────────────────────────────────────────


def test_sin_ajuste_guardado_gerencia_lo_ve_y_los_vendedores_no() -> None:
    ajustes = ServicioAjustesRoles(AlmacenFalso(None)).obtener()

    assert ajustes.ve_margen("admin") is True
    assert ajustes.ve_margen("gerente") is True
    assert ajustes.ve_margen("vendedor") is False
    # Un rol desconocido no ve más que el más restringido.
    assert ajustes.ve_margen("cajero-nuevo") is False
    assert ajustes.ve_margen(None) is False


@pytest.mark.parametrize(
    ("guardado", "gerente", "vendedor"),
    [
        ({}, True, False),
        ({"gerente": {"ve_margen": False}}, False, False),
        ({"vendedor": {"ve_margen": True}}, True, True),
        ({"gerente": {}, "vendedor": {}}, True, False),
        ({"gerente": None, "vendedor": {"ve_margen": None}}, True, False),
    ],
)
def test_lo_que_no_esta_guardado_toma_el_valor_por_defecto_de_su_rol(
    guardado: dict[str, Any], gerente: bool, vendedor: bool
) -> None:
    ajustes = AjustesRoles.model_validate(guardado)

    assert (ajustes.ve_margen("gerente"), ajustes.ve_margen("vendedor")) == (gerente, vendedor)


def test_el_admin_puede_volver_a_mostrarle_el_margen_a_los_vendedores() -> None:
    ajustes = ServicioAjustesRoles(AlmacenFalso(TODOS_LO_VEN)).obtener()

    assert ajustes.ve_margen("vendedor") is True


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
    assert otro_nodo.obtener().ve_margen("gerente") is True

    este.guardar(AjustesRoles.model_validate(NADIE_LO_VE))

    assert este.obtener().ve_margen("gerente") is False
    assert otro_nodo.obtener().ve_margen("gerente") is True  # todavía en caché
    reloj.ahora += ajustes_roles.CACHE_S + 1
    assert otro_nodo.obtener().ve_margen("gerente") is False


def test_con_supabase_caido_se_sigue_aplicando_lo_ultimo_configurado(tmp_path: Path) -> None:
    almacen, reloj = AlmacenFalso(NADIE_LO_VE), Reloj()
    copia = tmp_path / "copia.json"
    ServicioAjustesRoles(almacen, copia, reloj=reloj).obtener()

    almacen.caido = True
    # Un proceso recién reiniciado (sin memoria) usa la copia en disco, no el
    # valor por defecto (que dejaría a Gerencia ver el margen).
    reiniciado = ServicioAjustesRoles(almacen, copia, reloj=reloj)

    assert reiniciado.obtener().ve_margen("gerente") is False


def test_sin_nada_guardado_no_queda_una_copia_vieja_que_muestre_el_margen(
    tmp_path: Path,
) -> None:
    # Una versión anterior copiaba en disco sus valores por defecto (todos lo ven).
    copia = tmp_path / "copia.json"
    copia.write_text(AjustesRoles.model_validate(TODOS_LO_VEN).model_dump_json(), "utf-8")
    almacen, reloj = AlmacenFalso(None), Reloj()

    servicio = ServicioAjustesRoles(almacen, copia, reloj=reloj)
    assert servicio.obtener().ve_margen("vendedor") is False
    assert not copia.exists()

    almacen.caido = True
    reiniciado = ServicioAjustesRoles(almacen, copia, reloj=reloj)
    assert reiniciado.obtener().ve_margen("vendedor") is False


def test_guardar_sin_supabase_falla_y_no_cambia_nada() -> None:
    almacen = AlmacenFalso(None)
    servicio = ServicioAjustesRoles(almacen)
    assert servicio.obtener().ve_margen("vendedor") is False
    almacen.caido = True

    with pytest.raises(ErrorAjustes):
        servicio.guardar(AjustesRoles.model_validate(TODOS_LO_VEN))
    assert servicio.obtener().ve_margen("vendedor") is False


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


# ─── Movimientos → Ventas en la app real ─────────────────────────

#: Una factura real de MasVital: $30.000 de venta, $22.525 de costo.
_ITEM = {
    "num_item": 1, "cod_producto": "7702", "nombre": "PROTEINA WHEY 2LB", "cantidad": 1,
    "valor_unitario": 30000, "descuento_valor": 0, "iva_valor": 0, "total_detalle": 30000,
    "costo_unitario": 22525, "costo_total": 22525, "ganancia": 7475, "margen_pct": 24.9,
}
_FACTURA = {
    "num_documento": "3679", "cod_clase": "FVP", "prefijo": "FVP", "hora": "11:14",
    "cliente": "JULIANA DELGADO", "vendedor": "KARO", "cod_formapago": "F01",
    "nombre_formapago": "Contado/Efectivo", "subtotal": 30000, "total_descuentos": 0,
    "total_iva": 0, "total": 30000, "costo_total": 22525, "ganancia": 7475,
    "margen_pct": 24.9, "items": [_ITEM],
}


class RepoVentasFalso:
    """Lo que devuelven los repos en las 4 respuestas de Ventas que traen margen."""

    def get_sales_day_invoices(self, date: str) -> dict:
        return {
            "date": date, "total_facturas": 1, "total_dia": 30000, "total_costo": 22525,
            "total_ganancia": 7475, "total_items": 1, "invoices": [_FACTURA],
        }

    def get_sales_day_detail(self, date: str) -> dict:
        return {
            "date": date, "total_ventas": 30000, "total_facturas": 1, "ticket_promedio": 30000,
            "margen_bruto": 7475, "margen_porcentaje": 24.9, "items_por_factura": 1,
            "ticket_mas_alto": 30000, "distribucion_horaria": [], "hora_pico": None,
            "productos_top": [], "vendedores_top": [], "formas_pago": [], "comparativas": [],
        }

    def get_sales_month_detail(self, month: str) -> dict:
        return {
            "month": month, "margen_bruto": 1234567, "margen_porcentaje": 24.9,
            "vendedores_top": [], "formas_pago": [], "mejor_dia": None, "peor_dia": None,
            "aceleradores": [], "frenadores": [],
        }

    def get_sales_history_extended(self) -> dict:
        mes = {
            "mes": "2026-11", "revenue": 4958100, "margen": 1234567, "margen_pct": 24.9,
            "facturas": 380, "unidades": 850, "ticket_promedio": 13047,
        }
        return {
            "serie": [mes], "mejor_mes": mes, "peor_mes": mes, "yoy": [],
            "total_revenue": 4958100, "total_margen": 1234567,
        }


@pytest.fixture
def movimientos(produccion: TestClient):
    from motoshop_api.main import app
    from motoshop_api.metrics import router as metrics_router

    metrics_router._cache.clear()
    app.dependency_overrides[metrics_router.get_repo] = RepoVentasFalso
    yield produccion
    app.dependency_overrides.pop(metrics_router.get_repo, None)
    metrics_router._cache.clear()


_RUTAS_MOVIMIENTOS = (
    "/api/metrics/sales-day-invoices?date=2026-12-15",
    "/api/metrics/sales-day-detail?date=2026-12-15",
    "/api/metrics/sales-month-detail?month=2026-12",
    "/api/metrics/sales-history-extended",
)
#: Cifras de costo o ganancia que no deben salir del servidor hacia el vendedor.
_CIFRAS_DE_MARGEN = ("22525", "7475", "1234567", "24.9")


def _pedir(cliente: TestClient, ruta: str, usuario: str, rol: str):
    r = cliente.get(ruta, headers={**_usuario(usuario, rol), "X-Tenant": "masvital"})
    assert r.status_code == 200, f"{ruta}: {r.status_code} {r.text}"
    return r


@pytest.mark.parametrize("ruta", _RUTAS_MOVIMIENTOS)
def test_movimientos_no_le_manda_costo_ni_ganancia_al_vendedor_sin_permiso(
    movimientos: TestClient, ruta: str
) -> None:
    r = _pedir(movimientos, ruta, "karo", "vendedor")

    assert all(cifra not in r.text for cifra in _CIFRAS_DE_MARGEN), r.text


def test_movimientos_le_manda_al_vendedor_cada_factura_sin_costo_ni_ganancia(
    movimientos: TestClient,
) -> None:
    datos = _pedir(movimientos, _RUTAS_MOVIMIENTOS[0], "karo", "vendedor").json()

    def cifras(fila: dict[str, Any], *claves: str) -> tuple[Any, ...]:
        return tuple(fila[clave] for clave in claves)

    assert cifras(datos, "total_dia", "total_costo", "total_ganancia") == (30000, None, None)
    factura = datos["invoices"][0]
    assert cifras(factura, "total", "costo_total", "ganancia", "margen_pct") == (
        30000, None, None, None,
    )
    item = factura["items"][0]
    assert cifras(item, "total_detalle", "costo_unitario", "costo_total", "ganancia") == (
        30000, None, None, None,
    )


def test_sin_nada_guardado_movimientos_le_manda_el_margen_a_gerencia_y_no_al_vendedor(
    movimientos: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ajustes_roles, "_servicio", ServicioAjustesRoles(AlmacenFalso(None)))
    facturas = _RUTAS_MOVIMIENTOS[0]

    del_vendedor = _pedir(movimientos, facturas, "karo", "vendedor").json()
    del_gerente = _pedir(movimientos, facturas, "jenny", "gerente").json()

    assert del_vendedor["invoices"][0]["ganancia"] is None
    assert del_gerente["invoices"][0]["ganancia"] == 7475
    me = {**_usuario("karo", "vendedor"), "X-Tenant": "masvital"}
    assert movimientos.get("/api/auth/me", headers=me).json()["ve_margen"] is False


@pytest.mark.parametrize("ruta", _RUTAS_MOVIMIENTOS)
def test_movimientos_le_manda_el_margen_al_admin_y_a_quien_tiene_permiso(
    movimientos: TestClient, ruta: str
) -> None:
    for usuario, rol in (("javier", "admin"), ("jenny", "gerente")):
        r = _pedir(movimientos, ruta, usuario, rol)
        assert any(cifra in r.text for cifra in _CIFRAS_DE_MARGEN[:3]), (rol, r.text)

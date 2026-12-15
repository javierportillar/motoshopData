"""Ventas abiertas ("colgadas") compartidas en la PC del negocio.

- Cada caja guarda la foto de sus ventas en espera; el admin ve las de todas
  las cajeras y puede traer una a su caja.
- Una venta traída no vuelve a la cajera aunque su navegador la siga mandando,
  y ella se entera en ``tomadas``.
- La misma venta no se factura dos veces: la cajera no puede cobrar una venta
  que el admin se llevó, y el admin no se lleva una que se está cobrando.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.invoicing.repo import FakeInvoicesRepo, FakeInvoiceStore, get_invoices_repo
from motoshop_api.erp.journal import FakeJournalRepo
from motoshop_api.erp.pos.router import router as pos_router
from motoshop_api.erp.pos.ventas_abiertas import (
    COBRO_ABIERTO_S,
    EDAD_MAXIMA_S,
    AlmacenVentasAbiertas,
    VentaEnCobro,
    VentaNoDisponible,
    VentaNoValida,
    VentaTomada,
    get_almacen_ventas_abiertas,
)
from motoshop_api.erp.pos.ventas_abiertas_router import router as ventas_abiertas_router
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache


def _venta(venta_id: str, numero: int = 1, sku: str = "PROD1") -> dict:
    return {
        "id": venta_id,
        "numero": numero,
        "cart": [
            {"id": sku, "product": {"sku": sku, "name": "Bujía"}, "candet": 1, "total": 10000}
        ],
        "customer": {"id": "CF", "nit": "222222222222", "name": "CONSUMIDOR FINAL"},
        "documentType": "POS",
        "creadaEn": 1,
    }


@pytest.fixture
def almacen(tmp_path: Path) -> AlmacenVentasAbiertas:
    return AlmacenVentasAbiertas(tmp_path / "ventas.sqlite3")


# ─── Almacén ───────────────────────────────────────────────────


def test_la_caja_deja_guardadas_exactamente_sus_ventas(almacen: AlmacenVentasAbiertas) -> None:
    dos = [_venta("venta-a"), _venta("venta-b", 2)]
    almacen.sincronizar("masvital", "karo", "Karo", dos, "venta-b")
    almacen.sincronizar("masvital", "jenny", "Jenny", [_venta("venta-c")])

    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-b", 2)], "venta-b")

    filas = {f["venta_id"]: f for f in almacen.listar("masvital")}
    assert set(filas) == {"venta-b", "venta-c"}
    assert filas["venta-b"]["nombre_usuario"] == "Karo"
    assert filas["venta-b"]["activa"] is True
    assert filas["venta-b"]["venta"]["cart"][0]["product"]["sku"] == "PROD1"
    assert almacen.listar("motoshop") == []


def test_el_mismo_usuario_en_dos_equipos_no_borra_las_ventas_del_otro(
    almacen: AlmacenVentasAbiertas,
) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-pc")], dispositivo="pc")
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-cel")], dispositivo="cel")

    # El celular ya no tiene ventas: no borra la que está en la PC.
    almacen.sincronizar("masvital", "karo", "Karo", [], dispositivo="cel")

    assert [f["venta_id"] for f in almacen.listar("masvital")] == ["venta-pc"]


def test_el_admin_trae_una_venta_y_no_vuelve_a_la_cajera(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a", 2)])

    traida = almacen.tomar("masvital", "venta-a", "admin", "Javier")

    assert traida["de_nombre"] == "Karo"
    assert traida["venta"]["numero"] == 2
    # El navegador de Karo todavía la tiene y la vuelve a mandar.
    tomadas = almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a", 2)])
    assert [(t["venta_id"], t["por_nombre"], t["numero"]) for t in tomadas] == [
        ("venta-a", "Javier", 2)
    ]
    [fila] = almacen.listar("masvital")
    assert (fila["usuario"], fila["nombre_usuario"]) == ("admin", "Javier")
    # Karo ya no la tiene: su foto vacía no borra la venta del admin.
    almacen.sincronizar("masvital", "karo", "Karo", [])
    assert [f["usuario"] for f in almacen.listar("masvital")] == ["admin"]


def test_la_cajera_no_cobra_una_venta_que_se_llevo_el_admin(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")])
    almacen.tomar("masvital", "venta-a", "admin", "Javier")

    with pytest.raises(VentaTomada) as error:
        almacen.reservar_cobro("masvital", "venta-a", "karo")
    assert error.value.por_nombre == "Javier"
    almacen.reservar_cobro("masvital", "venta-a", "admin")


def test_el_admin_no_se_lleva_una_venta_que_se_esta_cobrando(
    almacen: AlmacenVentasAbiertas,
) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")])
    almacen.reservar_cobro("masvital", "venta-a", "karo", ahora=1000.0)

    with pytest.raises(VentaEnCobro):
        almacen.tomar("masvital", "venta-a", "admin", "Javier", ahora=1010.0)

    almacen.liberar_cobro("masvital", "venta-a")
    almacen.tomar("masvital", "venta-a", "admin", "Javier", ahora=1020.0)


def test_no_se_trae_una_venta_con_el_cobro_abierto_en_la_caja(
    almacen: AlmacenVentasAbiertas,
) -> None:
    # Karo minimizó el cobro esperando la verificación del banco: el cliente
    # quizá ya pagó, el admin no debe volver a cobrarle.
    almacen.sincronizar(
        "masvital", "karo", "Karo", [_venta("venta-a")], ahora=1000.0, en_cobro=["venta-a"]
    )
    assert almacen.listar("masvital", ahora=1010.0)[0]["en_cobro"] is True
    with pytest.raises(VentaEnCobro):
        almacen.tomar("masvital", "venta-a", "admin", "Javier", ahora=1010.0)

    # Si la caja de Karo deja de reportarse (se cerró), la venta se libera.
    tarde = 1000.0 + COBRO_ABIERTO_S + 1
    assert almacen.listar("masvital", ahora=tarde)[0]["en_cobro"] is False
    almacen.tomar("masvital", "venta-a", "admin", "Javier", ahora=tarde)


def test_cerrar_el_cobro_libera_la_venta(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")], en_cobro=["venta-a"])
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")], en_cobro=[])

    almacen.tomar("masvital", "venta-a", "admin", "Javier")


def test_una_venta_cobrada_ya_no_se_puede_traer(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")])
    almacen.marcar_cobrada("masvital", "venta-a")

    with pytest.raises(VentaNoDisponible):
        almacen.tomar("masvital", "venta-a", "admin", "Javier")


def test_la_hora_solo_cambia_si_la_venta_cambia(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")], ahora=1000.0)
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")], ahora=1020.0)
    assert almacen.listar("masvital", ahora=1030.0)[0]["actualizada_en"] == 1000.0

    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a", sku="P2")], ahora=1040.0)
    assert almacen.listar("masvital", ahora=1050.0)[0]["actualizada_en"] == 1040.0


def test_lo_viejo_se_olvida(almacen: AlmacenVentasAbiertas) -> None:
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")], ahora=1000.0)

    assert almacen.listar("masvital", ahora=1000.0 + EDAD_MAXIMA_S + 1) == []


def test_rechaza_lo_que_no_es_una_venta(almacen: AlmacenVentasAbiertas) -> None:
    with pytest.raises(VentaNoValida):
        almacen.sincronizar("masvital", "karo", "Karo", [{"id": "x'; DROP TABLE"}])
    with pytest.raises(VentaNoValida):
        almacen.sincronizar("masvital", "karo", "Karo", [_venta(f"v{i}") for i in range(7)])


# ─── Endpoints ─────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _tenant():
    _tenants_cache.clear()
    tenant = Tenant(
        id="masvital", nombre="MasVital", r2_object_key="masvital_gold.duckdb",
        local_db_path="/tmp/masvital_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache["masvital"] = tenant
    yield
    _tenants_cache.clear()
    _users_cache.clear()


def _client(almacen: AlmacenVentasAbiertas | None) -> tuple[TestClient, FakeInvoiceStore]:
    app = FastAPI()
    app.include_router(pos_router, dependencies=[Depends(require_route_module)])
    app.include_router(ventas_abiertas_router, dependencies=[Depends(require_route_module)])
    store = FakeInvoiceStore()
    repo = FakeInvoicesRepo(
        store=store, journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo()
    )
    app.dependency_overrides[get_invoices_repo] = lambda: repo
    app.dependency_overrides[get_almacen_ventas_abiertas] = lambda: almacen
    app.dependency_overrides[get_tenant] = lambda: "masvital"
    app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["masvital"]
    return TestClient(app), store


def _headers(username: str, role: str, nombre: str = "") -> dict:
    _users_cache[username] = User(
        username=username, display_name=nombre, hashed_password="x",
        email=f"{username}@test.com", role=role, tenants_allowed=["masvital"],
        allowed_modules=["pos", "erp-invoicing"], source="supabase",
    )
    token = create_access_token(username, role, ["masvital"])
    return {"Authorization": f"Bearer {token}", "X-Tenant": "masvital"}


_VENTA_POS = {
    "id": "9b0e1c2a-3b4d-4e5f-9a0b-c1d2e3f4a5b6",
    "documentType": "POS",
    "customer": {"id": "CF-222222222222", "nit": "222222222222", "name": "CONSUMIDOR FINAL"},
    "items": [
        {
            "product": {"sku": "PROD1", "name": "Bujía NGK", "unit": "UND"},
            "candet": 1,
            "valuni": 10000,
            "dctpes": 0,
            "ivapes": 0,
            "ipopes": 0,
        }
    ],
    "payments": [{"method": "EFECTIVO", "amount": 10000}],
    "cashier": "karo",
}


def test_admin_ve_y_trae_la_venta_de_otra_cajera(almacen: AlmacenVentasAbiertas) -> None:
    client, _ = _client(almacen)
    karo = _headers("karo", "vendedor", "Karo")
    admin = _headers("javier", "admin", "Javier")

    r = client.put(
        "/api/pos/ventas-abiertas/mias",
        json={"ventas": [_venta("venta-a", 2)], "activa_id": "venta-a"},
        headers=karo,
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"tomadas": []}

    lista = client.get("/api/pos/ventas-abiertas", headers=admin).json()["ventas"]
    assert [(v["venta_id"], v["nombre_usuario"], v["activa"], v["en_cobro"]) for v in lista] == [
        ("venta-a", "Karo", True, False)
    ]

    traida = client.post(
        "/api/pos/ventas-abiertas/venta-a/traer", json={"dispositivo": "caja-admin"}, headers=admin
    )
    assert traida.status_code == 200, traida.text
    assert traida.json()["de_nombre"] == "Karo"
    assert traida.json()["venta"]["id"] == "venta-a"

    aviso = client.put(
        "/api/pos/ventas-abiertas/mias", json={"ventas": [_venta("venta-a", 2)]}, headers=karo
    ).json()
    assert aviso["tomadas"][0]["por_nombre"] == "Javier"
    assert aviso["tomadas"][0]["numero"] == 2


def test_una_cajera_no_ve_ni_trae_ventas_ajenas(almacen: AlmacenVentasAbiertas) -> None:
    client, _ = _client(almacen)
    jenny = _headers("jenny", "vendedor")

    assert client.get("/api/pos/ventas-abiertas", headers=jenny).status_code == 403
    assert client.post("/api/pos/ventas-abiertas/venta-a/traer", headers=jenny).status_code == 403


def test_traer_una_venta_que_ya_no_esta_es_404(almacen: AlmacenVentasAbiertas) -> None:
    client, _ = _client(almacen)

    r = client.post("/api/pos/ventas-abiertas/venta-z/traer", headers=_headers("javier", "admin"))

    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "venta_no_disponible"


def test_sin_pc_responde_503_y_la_caja_sigue_con_su_navegador() -> None:
    client, _ = _client(None)

    r = client.put(
        "/api/pos/ventas-abiertas/mias", json={"ventas": []}, headers=_headers("karo", "vendedor")
    )

    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "ventas_abiertas_sin_nodo"


def test_cobrar_una_venta_que_se_llevo_el_admin_es_409_y_no_factura(
    almacen: AlmacenVentasAbiertas,
) -> None:
    client, store = _client(almacen)
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")])
    almacen.tomar("masvital", "venta-a", "javier", "Javier")

    r = client.post(
        "/api/pos/sales",
        json={**_VENTA_POS, "venta_abierta_id": "venta-a"},
        headers=_headers("karo", "vendedor", "Karo"),
    )

    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "venta_tomada"
    assert "Javier" in r.json()["detail"]["message"]
    assert store.facventas == []


def test_cobrar_la_propia_venta_la_saca_de_las_colgadas(almacen: AlmacenVentasAbiertas) -> None:
    client, store = _client(almacen)
    almacen.sincronizar("masvital", "karo", "Karo", [_venta("venta-a")])

    r = client.post(
        "/api/pos/sales",
        json={**_VENTA_POS, "venta_abierta_id": "venta-a"},
        headers=_headers("karo", "vendedor", "Karo"),
    )

    assert r.status_code == 201, r.text
    assert store.facventas
    assert almacen.listar("masvital") == []


def test_una_venta_sin_pestana_se_factura_como_siempre() -> None:
    client, store = _client(None)

    r = client.post("/api/pos/sales", json=_VENTA_POS, headers=_headers("karo", "vendedor"))

    assert r.status_code == 201, r.text
    assert store.facventas

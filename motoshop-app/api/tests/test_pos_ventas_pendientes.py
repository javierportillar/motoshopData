"""Ventas cobradas que no llegaron a SgHermes, vistas y enviadas por el admin.

- La caja deja en la nube la copia de sus pendientes; el admin ve las de todas
  las cajas aunque la PC del negocio esté caída.
- El admin las envía desde su PC: la factura sale a nombre de quien vendió.
- La misma venta nunca se factura dos veces, ni enviándola a la vez.
"""

from __future__ import annotations

import datetime
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.config import settings
from motoshop_api.erp.guards import require_erp_tenant, require_erp_tenant_any_node
from motoshop_api.erp.idempotency import FakeIdempotencyRepo, get_idempotency_repo
from motoshop_api.erp.invoicing import repo as invoicing_repo
from motoshop_api.erp.invoicing.repo import FakeInvoicesRepo, FakeInvoiceStore, get_invoices_repo
from motoshop_api.erp.journal import FakeJournalRepo
from motoshop_api.erp.pos import router as pos_router_mod
from motoshop_api.erp.pos.router import router as pos_router
from motoshop_api.erp.pos.ventas_pendientes import (
    BUCKET,
    AlmacenPendientesMemoria,
    ErrorPendientes,
    PendienteNoValida,
    SupabaseAlmacenPendientes,
    get_almacen_pendientes,
)
from motoshop_api.erp.pos.ventas_pendientes_router import router as pendientes_router
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

_ID = "9b0e1c2a-3b4d-4e5f-9a0b-c1d2e3f4a5b6"
_RUTA = "/api/pos/ventas-pendientes"
_NIT_KARO = "59678982"
_NIT_ADMIN = "87940622"


def _venta(venta_id: str = _ID, **cambios) -> dict:
    return {
        "id": venta_id,
        "tenant": "masvital",
        "documentType": "POS_TICKET",
        "createdAt": "2026-12-21T21:50:17.000Z",
        "customer": {"id": "CF-222222222", "nit": "222222222", "name": "Consumidor Final"},
        "items": [
            {
                "id": "l1",
                "product": {"sku": "PROD1", "name": "OMEGA 3", "unit": "UND"},
                "candet": 1,
                "valuni": 42900,
                "dctpes": 0,
                "ivapes": 0,
                "ipopes": 0,
                "totdet": 42900,
            }
        ],
        "totals": {"total": 42900},
        "payments": [{"id": "p1", "method": "EFECTIVO", "amount": 42900}],
        "cashier": "Karo",
        "status": "PENDING_SYNC",
        **cambios,
    }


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


class _Caja:
    """La API de la PC con un SgHermes de mentira."""

    def __init__(self, almacen: AlmacenPendientesMemoria | None) -> None:
        self.almacen = almacen
        self.store = FakeInvoiceStore()
        for nit, nombre in ((_NIT_KARO, "KAROLINA"), (_NIT_ADMIN, "JAVIER")):
            self.store.sellers[nit] = {"nitter": nit, "nomcom": nombre, "inater": "NO"}
        self.journal = FakeJournalRepo()
        idempotencia = FakeIdempotencyRepo()
        self.repo = FakeInvoicesRepo(
            store=self.store, journal=self.journal, idempotency=idempotencia
        )
        app = FastAPI()
        for router in (pos_router, pendientes_router):
            app.include_router(router, dependencies=[Depends(require_route_module)])
        app.dependency_overrides[get_invoices_repo] = lambda: self.repo
        app.dependency_overrides[get_idempotency_repo] = lambda: idempotencia
        app.dependency_overrides[get_almacen_pendientes] = lambda: self.almacen
        app.dependency_overrides[get_tenant] = lambda: "masvital"
        app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["masvital"]
        app.dependency_overrides[require_erp_tenant_any_node] = lambda: _tenants_cache["masvital"]
        self.http = TestClient(app)


@pytest.fixture
def caja() -> _Caja:
    return _Caja(AlmacenPendientesMemoria())


def _headers(username: str, role: str, nombre: str = "", nit: str = "") -> dict:
    _users_cache[username] = User(
        username=username, display_name=nombre, hashed_password="x",
        email=f"{username}@test.com", role=role, tenants_allowed=["masvital"],
        allowed_modules=["pos", "erp-invoicing"], source="supabase",
        hermes_nits={"masvital": nit} if nit else {},
    )
    token = create_access_token(username, role, ["masvital"])
    return {"Authorization": f"Bearer {token}", "X-Tenant": "masvital"}


def _karo() -> dict:
    return _headers("karo", "vendedor", "Karo", _NIT_KARO)


def _admin() -> dict:
    return _headers("javier", "admin", "Javier", _NIT_ADMIN)


def _dejar(caja: _Caja, venta: dict, headers: dict) -> None:
    r = caja.http.put(f"{_RUTA}/mias", json={"ventas": [venta]}, headers=headers)
    assert r.status_code == 200, r.text


# ─── Verlas ────────────────────────────────────────────────────


def test_el_admin_ve_las_pendientes_de_todas_las_cajas(caja: _Caja) -> None:
    _dejar(caja, _venta("venta-b", createdAt="2026-12-21T21:57:12.000Z"), _karo())
    _dejar(caja, _venta("venta-a"), _headers("jenny", "vendedor", "Jenny"))

    r = caja.http.get(_RUTA, headers=_admin())

    assert r.status_code == 200, r.text
    ventas = r.json()["ventas"]
    # De la más vieja a la más nueva, con la venta completa.
    assert [(v["venta_id"], v["nombre_usuario"]) for v in ventas] == [
        ("venta-a", "Jenny"), ("venta-b", "Karo"),
    ]
    assert ventas[0]["venta"]["items"][0]["product"]["name"] == "OMEGA 3"


def test_una_cajera_no_ve_ni_envia_las_de_otras_cajas(caja: _Caja) -> None:
    _dejar(caja, _venta(), _karo())
    jenny = _headers("jenny", "vendedor", "Jenny")

    assert caja.http.get(_RUTA, headers=jenny).status_code == 403
    assert caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=jenny).status_code == 403
    assert caja.store.facventas == []


def test_la_que_la_caja_ya_no_tiene_sale_de_la_lista(caja: _Caja) -> None:
    _dejar(caja, _venta(), _karo())

    caja.http.put(f"{_RUTA}/mias", json={"retiradas": [_ID, "nunca-estuvo"]}, headers=_karo())

    assert caja.http.get(_RUTA, headers=_admin()).json()["ventas"] == []


def test_ids_raros_no_llegan_al_almacen(caja: _Caja) -> None:
    for malo in ("../motoshop/x", "", "a/b"):
        r = caja.http.put(f"{_RUTA}/mias", json={"ventas": [_venta(malo)]}, headers=_karo())
        assert r.status_code == 422, malo
    assert caja.almacen is not None and caja.almacen.objetos == {}


def test_sin_nube_responde_503_para_probar_otro_nodo() -> None:
    caja = _Caja(None)

    r = caja.http.put(f"{_RUTA}/mias", json={"ventas": [_venta()]}, headers=_karo())

    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "pendientes_sin_nube"


# ─── Enviarlas ─────────────────────────────────────────────────


def test_el_admin_la_envia_y_la_factura_sale_a_nombre_de_quien_vendio(caja: _Caja) -> None:
    _dejar(caja, _venta(), _karo())

    r = caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin())

    assert r.status_code == 201, r.text
    assert r.json()["cajero"] == {"nit": _NIT_KARO, "nombre": "Karo", "elegido": False}
    [factura] = caja.store.facventas
    assert (factura["nitvend"], factura["codemp"]) == (_NIT_KARO, _NIT_KARO)
    # En la auditoría queda quién la envió.
    assert [e["actor"] for e in caja.journal.entries] == ["javier"]
    assert caja.http.get(_RUTA, headers=_admin()).json()["ventas"] == []


def test_si_otra_cajera_dejo_la_copia_manda_el_nombre_de_la_venta(caja: _Caja) -> None:
    _karo()
    _dejar(caja, _venta(), _headers("jenny", "vendedor", "Jenny"))

    r = caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin())

    assert r.json()["cajero"]["nombre"] == "Karo"
    assert caja.store.facventas[0]["nitvend"] == _NIT_KARO


def test_si_la_caja_ya_la_habia_enviado_no_crea_otra_factura(caja: _Caja) -> None:
    karo = _karo()
    _dejar(caja, _venta(), karo)
    primera = caja.http.post("/api/pos/sales", json=_venta(), headers=karo).json()

    segunda = caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin()).json()

    assert segunda["documentNumber"] == primera["documentNumber"]
    assert len(caja.store.facventas) == 1


def test_la_caja_y_el_admin_a_la_vez_crean_una_sola_factura(
    caja: _Caja, monkeypatch: pytest.MonkeyPatch
) -> None:
    karo, admin = _karo(), _admin()
    _dejar(caja, _venta(), karo)
    guardar = caja.store.commit

    def guardar_lento() -> None:
        time.sleep(0.3)
        guardar()

    monkeypatch.setattr(caja.store, "commit", guardar_lento)
    salida = threading.Barrier(2)
    documentos: list[str] = []

    def enviar(ruta: str, headers: dict, cuerpo: dict | None) -> None:
        salida.wait()
        r = caja.http.post(ruta, json=cuerpo, headers=headers)
        documentos.append(r.json().get("documentNumber", r.text))

    hilos = [
        threading.Thread(target=enviar, args=("/api/pos/sales", karo, _venta())),
        threading.Thread(target=enviar, args=(f"{_RUTA}/{_ID}/enviar", admin, None)),
    ]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert len(caja.store.facventas) == 1
    assert len(set(documentos)) == 1, documentos
    assert invoicing_repo._claves_en_curso == {}


def test_si_sghermes_la_rechaza_el_admin_ve_por_que_y_sigue_pendiente(caja: _Caja) -> None:
    venta = _venta()
    venta["items"][0]["product"]["sku"] = "NO-EXISTE"
    _dejar(caja, venta, _karo())

    r = caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin())

    assert r.status_code == 422
    assert "El producto no existe" in r.text
    assert caja.store.facventas == []
    assert len(caja.http.get(_RUTA, headers=_admin()).json()["ventas"]) == 1


def test_enviar_una_que_ya_no_esta_es_404(caja: _Caja) -> None:
    r = caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin())

    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "pendiente_no_disponible"


def test_si_la_copia_no_se_puede_quitar_la_factura_vale_igual(
    caja: _Caja, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dejar(caja, _venta(), _karo())

    def falla(*_args) -> None:
        raise ErrorPendientes("ConnectTimeout")

    monkeypatch.setattr(caja.almacen, "borrar", falla)

    assert caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin()).status_code == 201
    assert len(caja.store.facventas) == 1


# ─── Saber cuáles ya entraron ──────────────────────────────────


def test_estado_dice_cuales_ya_son_factura(caja: _Caja) -> None:
    karo = _karo()
    factura = caja.http.post("/api/pos/sales", json=_venta(), headers=karo).json()

    r = caja.http.post(f"{_RUTA}/estado", json={"ids": [_ID, "otra-venta"]}, headers=karo)

    assert r.status_code == 200, r.text
    assert r.json() == {"registradas": {_ID: factura["documentNumber"]}}


def test_la_nube_no_dice_el_estado_ni_factura(
    caja: _Caja, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dejar(caja, _venta(), _karo())
    monkeypatch.setenv("RENDER", "true")

    for ruta in (f"{_RUTA}/estado", f"{_RUTA}/{_ID}/enviar"):
        r = caja.http.post(ruta, json={"ids": [_ID]}, headers=_admin())
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "pendientes_sin_nodo"
    # Pero sí las muestra: es lo que se ve con la PC del negocio caída.
    assert len(caja.http.get(_RUTA, headers=_admin()).json()["ventas"]) == 1


# ─── Supabase Storage ──────────────────────────────────────────


class _StorageFalso:
    """Lo que usa el almacén de la API de Supabase Storage."""

    def __init__(self) -> None:
        self.bucket: dict | None = None
        self.objetos: dict[str, bytes] = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        ruta = req.url.path.removeprefix("/storage/v1")
        if ruta == f"/bucket/{BUCKET}":
            return httpx.Response(200 if self.bucket else 400, json=self.bucket or {})
        if ruta == "/bucket":
            self.bucket = json.loads(req.content)
            return httpx.Response(200, json={})
        if ruta == f"/object/list/{BUCKET}":
            prefijo = json.loads(req.content)["prefix"] + "/"
            return httpx.Response(200, json=[
                {"id": "x", "name": clave.removeprefix(prefijo)}
                for clave in self.objetos if clave.startswith(prefijo)
            ])
        if req.method == "DELETE" and ruta == f"/object/{BUCKET}":
            for clave in json.loads(req.content)["prefixes"]:
                self.objetos.pop(clave, None)
            return httpx.Response(200, json=[])
        clave = ruta.removeprefix(f"/object/{BUCKET}/")
        if req.method == "POST":
            self.objetos[clave] = req.content
            return httpx.Response(200, json={})
        if clave not in self.objetos:
            return httpx.Response(400, json={"error": "not_found"})
        return httpx.Response(200, content=self.objetos[clave])


@pytest.fixture
def _supabase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "supabase_url", "https://ejemplo.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_key", "llave-de-prueba")


def test_supabase_guarda_lista_lee_y_borra_por_negocio(_supabase: None) -> None:
    storage = _StorageFalso()
    almacen = SupabaseAlmacenPendientes(httpx.MockTransport(storage))

    for venta_id in ("a", "b"):
        almacen.guardar("masvital", venta_id, {"venta_id": venta_id, "nombre": "Jamón"})
    almacen.guardar("motoshop", "c", {"venta_id": "c"})

    assert storage.bucket is not None and storage.bucket["public"] is False
    assert {c["venta_id"] for c in almacen.listar("masvital")} == {"a", "b"}
    assert almacen.leer("masvital", "a") == {"venta_id": "a", "nombre": "Jamón"}
    assert almacen.leer("masvital", "c") is None
    almacen.borrar("masvital", "a")
    assert [c["venta_id"] for c in almacen.listar("masvital")] == ["b"]


def test_supabase_caido_es_un_error_y_no_una_lista_vacia(_supabase: None) -> None:
    def sin_red(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("sin red")

    for respuesta in (sin_red, lambda _req: httpx.Response(500)):
        almacen = SupabaseAlmacenPendientes(httpx.MockTransport(respuesta))
        with pytest.raises(ErrorPendientes):
            almacen.listar("masvital")
        with pytest.raises(ErrorPendientes):
            almacen.guardar("masvital", "a", {})


def test_una_venta_enorme_no_se_guarda() -> None:
    with pytest.raises(PendienteNoValida):
        AlmacenPendientesMemoria().guardar("masvital", "a", {"x": "y" * 400_000})


# ── la hora de la factura ────────────────────────────────────────────────


def _iso(momento: datetime.datetime) -> str:
    """Como lo manda el navegador: UTC con Z."""
    utc = momento.astimezone(datetime.UTC).isoformat(timespec="milliseconds")
    return utc.replace("+00:00", "Z")


@pytest.fixture
def tarde(monkeypatch: pytest.MonkeyPatch) -> datetime.datetime:
    """Son las 6:56 p. m.: fija el reloj para no depender de la medianoche."""
    ahora = datetime.datetime(2026, 12, 21, 18, 56, 10)

    class _Reloj(datetime.datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return ahora if tz is None else ahora.astimezone(tz)

    monkeypatch.setattr(invoicing_repo, "datetime", _Reloj)
    monkeypatch.setattr(
        pos_router_mod, "datetime", SimpleNamespace(**{**vars(datetime), "datetime": _Reloj})
    )
    return ahora


_COBRO = datetime.datetime(2026, 12, 21, 16, 50, 17)


def _vender(caja: _Caja, venta: dict) -> dict:
    r = caja.http.post(
        "/api/pos/sales", json=venta, headers={**_karo(), "Idempotency-Key": venta["id"]}
    )
    assert r.status_code == 201, r.text
    return caja.store.facventas[0]


@pytest.mark.parametrize("camino", ["caja", "admin"])
def test_la_pendiente_del_dia_lleva_la_hora_en_que_se_cobro(
    caja: _Caja, tarde: datetime.datetime, camino: str
) -> None:
    venta = _venta(createdAt=_iso(_COBRO), offline=True)
    if camino == "caja":
        _vender(caja, venta)
    else:
        _dejar(caja, venta, _karo())
        assert caja.http.post(f"{_RUTA}/{_ID}/enviar", headers=_admin()).status_code == 201
    factura = caja.store.facventas[0]
    assert factura["fecfven"] == _COBRO
    # El pago y el asiento van con la misma hora que la factura.
    assert {p["fecdoc"] for p in caja.store.detapago} == {_COBRO}
    assert {a["fecdoc"] for a in caja.store.detcuentas} == {_COBRO}
    assert not factura["obsfven"]


def test_la_de_otro_dia_lleva_la_fecha_del_envio_y_dice_cuando_se_cobro(
    caja: _Caja, tarde: datetime.datetime
) -> None:
    ayer = _COBRO - datetime.timedelta(days=1)
    factura = _vender(caja, _venta(createdAt=_iso(ayer), offline=True, notes="Para llevar"))
    assert factura["fecfven"] == tarde
    assert factura["obsfven"] == "Cobrada el 20/12/2026 16:50. Para llevar"


@pytest.mark.parametrize(
    "cambios",
    [
        # Venta normal: manda el reloj de la PC aunque el de la caja esté atrasado.
        {"createdAt": _iso(_COBRO)},
        {"createdAt": _iso(_COBRO), "offline": False},
        # Reloj de la caja adelantado, o dato ilegible.
        {"createdAt": _iso(_COBRO + datetime.timedelta(hours=5)), "offline": True},
        {"createdAt": "ayer", "offline": True},
        {"createdAt": "2026-12-21T16:50:17", "offline": True},
        {"createdAt": None, "offline": True},
    ],
)
def test_en_los_demas_casos_lleva_la_hora_de_la_pc(
    caja: _Caja, tarde: datetime.datetime, cambios: dict
) -> None:
    assert _vender(caja, _venta(**cambios))["fecfven"] == tarde

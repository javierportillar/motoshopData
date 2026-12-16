"""Cambiar el cajero de la venta en la caja (pedido del 2026-12-16).

La caja puede elegir quién es el cajero de la venta en curso, entre los
vendedores y empleados activos de SgHermes del negocio (``venter``/``empter``),
como el escritorio, que elige vendedor en cada factura. La factura queda con
ese cajero en ``nitvend``/``venfven``/``codemp`` y la respuesta lo devuelve
para que la tirilla imprima el mismo nombre. El usuario con sesión sigue en
el journal (``actor``) y el listado de facturas lo muestra como «registro».

Datos de referencia (lectura del 2026-12-16): en MotoShop las facturas de
escritorio llevan a KAROL NATALIA (1116274616) o a PAOLA ANDREA (59678982),
que no tienen usuario en la app.
"""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.invoicing.repo import (
    FakeInvoicesRepo,
    FakeInvoiceStore,
    get_invoices_repo,
)
from motoshop_api.erp.journal import FakeJournalRepo
from motoshop_api.erp.masters.repo import FakeMastersStore, FakeTercerosRepo, get_terceros_repo
from motoshop_api.erp.pos.router import router as pos_router
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

_IDEM = "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f"

_BODY = {
    "id": _IDEM,
    "documentType": "POS",
    "customer": {"id": "CF-222222222", "nit": "222222222", "name": "CONSUMIDOR FINAL"},
    "items": [
        {
            "product": {"sku": "PROD1", "name": "Bujía NGK", "unit": "UND"},
            "candet": 1,
            "valuni": 10000,
        }
    ],
    "payments": [{"method": "EFECTIVO", "amount": 10000}],
    "cashier": "texto de pantalla",
}

#: Terceros de SgHermes (columnas reales: venter/empter/inater = 'SI'/'NO').
_TERCEROS = {
    "1116274616": {
        "nitter": "1116274616", "nomcom": "KAROL  NATALIA BURGOS BUSTOS",
        "venter": "SI", "empter": "SI", "inater": "NO",
    },
    "59678982": {
        "nitter": "59678982", "nomcom": "PAOLA ANDREA OTEGA E",
        "venter": "SI", "empter": "SI", "inater": "NO",
    },
    "87940622": {
        "nitter": "87940622", "nomcom": "HAROL CAICEDO",
        "venter": "NO", "empter": "SI", "inater": "NO",
    },
    "55555555": {
        "nitter": "55555555", "nomcom": "VENDEDOR RETIRADO",
        "venter": "SI", "empter": "NO", "inater": "SI",
    },
    "222222222": {
        "nitter": "222222222", "nomcom": "CONSUMIDOR FINAL",
        "venter": "NO", "empter": "NO", "inater": "NO",
    },
    # Vinculado a un usuario aunque no esté marcado como vendedor.
    "12345678": {
        "nitter": "12345678", "nomcom": "SOCIA SIN MARCA",
        "venter": "NO", "empter": "NO", "inater": "NO",
    },
}


@pytest.fixture(autouse=True)
def _estado():
    _tenants_cache.clear()
    tenant = Tenant(
        id="motoshop",
        nombre="MotoShop",
        r2_object_key="motoshop_gold.duckdb",
        local_db_path="/tmp/motoshop_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache["motoshop"] = tenant
    yield
    _tenants_cache.clear()
    _users_cache.clear()


def _client(
    *, modulos: list[str] | None = None, enlace: str | None = None, rol: str = "vendedor"
):
    store = FakeInvoiceStore()
    # El motor valida el vendedor contra su propio maestro.
    for nit in ("59678982", "87940622", "12345678"):
        store.sellers[nit] = {
            "nitter": nit, "nomcom": _TERCEROS[nit]["nomcom"], "inater": "NO",
        }
    journal = FakeJournalRepo()
    repo = FakeInvoicesRepo(store=store, journal=journal, idempotency=FakeIdempotencyRepo())
    maestros = FakeMastersStore()
    maestros.terceros.update({nit: dict(fila) for nit, fila in _TERCEROS.items()})

    app = FastAPI()
    app.include_router(pos_router, prefix="", dependencies=[Depends(require_route_module)])
    app.dependency_overrides[get_invoices_repo] = lambda: repo
    app.dependency_overrides[get_terceros_repo] = lambda: FakeTercerosRepo(maestros)
    app.dependency_overrides[get_tenant] = lambda: "motoshop"
    app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["motoshop"]
    user = User(
        username="caja",
        display_name="CAJA PRINCIPAL",
        hashed_password="x",
        email="caja@test.com",
        role=rol,
        tenants_allowed=["motoshop"],
        allowed_modules=["erp-invoicing"] if modulos is None else modulos,
        source="supabase",
        hermes_nits={"motoshop": enlace} if enlace else {},
    )
    _users_cache["caja"] = user
    app.dependency_overrides[get_current_user] = lambda: user
    token = create_access_token("caja", rol, ["motoshop"])
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Tenant": "motoshop",
        "X-Idempotency-Key": _IDEM,
    }
    return TestClient(app, headers=headers), store, journal


# ─── la lista de cajeros ─────────────────────────────────────────


def _usuario_app(
    username: str,
    nombre: str,
    nit: str,
    *,
    negocios: list[str] | None = None,
    activo: bool = True,
) -> None:
    """Un usuario de la app con NIT de SgHermes en MotoShop."""
    _users_cache[username] = User(
        username=username, display_name=nombre, hashed_password="x",
        email=f"{username}@test.com", role="vendedor",
        tenants_allowed=["motoshop"] if negocios is None else negocios,
        source="supabase", active=activo, hermes_nits={"motoshop": nit},
    )


def test_lista_vendedores_y_empleados_activos_de_sghermes():
    client, _store, _journal = _client()
    resp = client.get("/api/pos/cajeros")

    assert resp.status_code == 200, resp.text
    # Activos y vendedores o empleados; sin el retirado ni el cliente.
    # Los nombres sin los espacios dobles de nomcom, en orden alfabético.
    assert resp.json()["cajeros"] == [
        {"nit": "87940622", "nombre": "HAROL CAICEDO", "origen": "sghermes"},
        {"nit": "1116274616", "nombre": "KAROL NATALIA BURGOS BUSTOS", "origen": "sghermes"},
        {"nit": "59678982", "nombre": "PAOLA ANDREA OTEGA E", "origen": "sghermes"},
    ]


def test_el_nit_vinculado_al_usuario_siempre_esta_en_la_lista():
    client, _store, _journal = _client(enlace="12345678")
    data = client.get("/api/pos/cajeros").json()

    assert data["propio"] == "12345678"
    # Con el nombre de su usuario, como sale en la tirilla cuando él vende.
    assert {"nit": "12345678", "nombre": "CAJA PRINCIPAL", "origen": "sghermes"} in data["cajeros"]


def test_el_admin_ve_aparte_los_usuarios_de_la_app():
    """Pedido del 2026-12-16: «que pueda ver desplegada ambas como admin»."""
    _usuario_app("karol", "KAROL BURGOS", "1116274616")  # está en las dos listas
    _usuario_app("socia", "SOCIA", "12345678")  # SgHermes no la marca como personal
    _usuario_app("retirada", "PAOLA (RETIRADA)", "59678982", activo=False)
    _usuario_app("otra", "DE MASVITAL", "87940622", negocios=["masvital"])
    client, _store, _journal = _client(rol="admin")
    data = client.get("/api/pos/cajeros").json()

    # Primero los usuarios de la app; quien está en las dos, una vez y como usuario.
    assert data["cajeros"] == [
        {"nit": "1116274616", "nombre": "KAROL BURGOS", "origen": "app", "usuario": "karol"},
        {"nit": "12345678", "nombre": "SOCIA", "origen": "app", "usuario": "socia"},
        {"nit": "87940622", "nombre": "HAROL CAICEDO", "origen": "sghermes"},
        {"nit": "59678982", "nombre": "PAOLA ANDREA OTEGA E", "origen": "sghermes"},
    ]


def test_el_vendedor_ve_solo_los_de_sghermes():
    """«Si es vendedor solo los de sghermes»: sin los usuarios que no son personal."""
    _usuario_app("karol", "KAROL BURGOS", "1116274616")
    _usuario_app("socia", "SOCIA", "12345678")
    client, _store, _journal = _client()
    data = client.get("/api/pos/cajeros").json()

    assert [c["nit"] for c in data["cajeros"]] == ["87940622", "1116274616", "59678982"]
    assert {c["origen"] for c in data["cajeros"]} == {"sghermes"}
    # Karol está en SgHermes y tiene usuario: se ve con el nombre de su usuario.
    assert data["cajeros"][1]["nombre"] == "KAROL BURGOS"


def test_un_usuario_inactivo_en_sghermes_no_sale_ni_para_el_admin():
    _usuario_app("retirado", "RETIRADO", "55555555")
    client, _store, _journal = _client(rol="admin")
    nits = [c["nit"] for c in client.get("/api/pos/cajeros").json()["cajeros"]]

    assert "55555555" not in nits


def test_sin_vinculo_propio_es_nulo():
    client, _store, _journal = _client()
    assert client.get("/api/pos/cajeros").json()["propio"] is None


def test_la_lista_pide_el_permiso_de_vender():
    client, _store, _journal = _client(modulos=["pos"])
    assert client.get("/api/pos/cajeros").status_code == 403


# ─── la venta con otro cajero ────────────────────────────────────


def test_la_factura_queda_con_el_cajero_elegido():
    client, store, journal = _client(enlace="1116274616")
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "59678982"})

    assert resp.status_code == 201, resp.text
    header = store.facventas[0]
    assert header["nitvend"] == "59678982"
    assert header["venfven"] == "PAOLA ANDREA OTEGA E"
    assert header["codemp"] == "59678982"
    assert {row["codemp"] for row in store.detapago} == {"59678982"}
    assert {row["codemp"] for row in store.detcuentas} == {"59678982"}
    # Quien tenía la sesión queda en el journal.
    assert journal.entries[-1]["actor"] == "caja"
    assert resp.json()["cajero"] == {
        "nit": "59678982",
        "nombre": "PAOLA ANDREA OTEGA E",
        "elegido": True,
    }


def test_el_nombre_del_cajero_se_escribe_como_en_sghermes():
    """`venfven` copia `nomcom` tal cual; la respuesta lo muestra limpio."""
    client, store, _journal = _client(enlace="59678982")
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "1116274616"})

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["venfven"] == "KAROL  NATALIA BURGOS BUSTOS"
    assert resp.json()["cajero"]["nombre"] == "KAROL NATALIA BURGOS BUSTOS"


def test_un_empleado_que_no_es_vendedor_tambien_puede_ser_cajero():
    client, store, _journal = _client()
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "87940622"})

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["nitvend"] == "87940622"


def test_el_admin_factura_con_un_usuario_de_la_app_que_no_es_personal():
    _usuario_app("socia", "SOCIA", "12345678")
    client, store, journal = _client(rol="admin")
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "12345678"})

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["nitvend"] == "12345678"
    assert store.facventas[0]["venfven"] == "SOCIA SIN MARCA"
    assert journal.entries[-1]["actor"] == "caja"
    # La tirilla con el nombre de su usuario, como cuando ella misma vende.
    assert resp.json()["cajero"] == {"nit": "12345678", "nombre": "SOCIA", "elegido": True}


def test_el_vendedor_no_factura_con_un_usuario_que_no_es_personal():
    _usuario_app("socia", "SOCIA", "12345678")
    client, store, _journal = _client()
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "12345678"})

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "pos_cajero_invalido"
    assert store.facventas == []


def test_con_vendedor_obligatorio_un_usuario_sin_nit_vende_eligiendo_cajero():
    """MotoShop exige vendedor: `vendedor1` (sin NIT) hoy no puede facturar."""
    _tenants_cache["motoshop"].erp.vendedor_obligatorio = True
    client, store, _journal = _client()
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "59678982"})

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["nitvend"] == "59678982"


@pytest.mark.parametrize(
    "nit",
    ["55555555", "222222222", "99999999"],
    ids=["inactivo", "no_es_personal", "no_existe"],
)
def test_un_cajero_que_no_sirve_se_rechaza_sin_escribir(nit):
    client, store, journal = _client(enlace="1116274616")
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": nit})

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "pos_cajero_invalido"
    assert nit in detail["message"]
    assert store.facventas == []
    assert journal.entries == []


def test_elegir_al_mismo_usuario_es_la_venta_de_siempre():
    client, store, _journal = _client(enlace="1116274616")
    resp = client.post("/api/pos/sales", json={**_BODY, "cajero_nit": "1116274616"})

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["nitvend"] == "1116274616"
    assert resp.json()["cajero"] == {
        "nit": "1116274616",
        "nombre": "CAJA PRINCIPAL",
        "elegido": False,
    }


def test_sin_cajero_elegido_responde_el_usuario_con_sesion():
    client, store, _journal = _client(enlace="1116274616")
    resp = client.post("/api/pos/sales", json=_BODY)

    assert resp.status_code == 201, resp.text
    assert store.facventas[0]["nitvend"] == "1116274616"
    assert resp.json()["cajero"]["nombre"] == "CAJA PRINCIPAL"
    assert resp.json()["cajero"]["elegido"] is False


# ─── el listado de facturas ──────────────────────────────────────


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path/'erp.db'}")
    with eng.begin() as conn:
        conn.execute(text("""
            CREATE TABLE app_doc_journal (
                id INTEGER PRIMARY KEY, codclas TEXT, pref TEXT, docnum INTEGER,
                status TEXT, doc_type TEXT, tenant TEXT, empresa TEXT, actor TEXT,
                request_id TEXT, idempotency_key TEXT, error_msg TEXT,
                created_at TEXT, updated_at TEXT
            )"""))
        conn.execute(text("""
            CREATE TABLE facventas (
                numfven TEXT, codclas TEXT, prefven TEXT, fecfven TEXT, nitter TEXT,
                clifven TEXT, nitvend TEXT, venfven TEXT, codemp TEXT, codcaj TEXT,
                codpag TEXT, totfven REAL, estfven TEXT
            )"""))
        for tabla in (
            "detfventas (numfven TEXT, codclas TEXT, numite INTEGER, codprod TEXT, "
            "nomdet TEXT, candet REAL, valuni REAL, totdet REAL, codbod TEXT, codmed TEXT)",
            "detapago (numnum TEXT, codclas TEXT, codpag TEXT, valpag REAL, estado TEXT)",
            "motanudoc (numnum TEXT, codclas TEXT, fecanu TEXT, motanu TEXT, tipo TEXT)",
            "formapago (codpag TEXT PRIMARY KEY, forpag TEXT)",
        ):
            conn.execute(text(f"CREATE TABLE {tabla}"))
        facturas = [
            # (numero, actor, nitvend, venfven, codemp)
            ("10", "caja", "59678982", "PAOLA ANDREA OTEGA E", "59678982"),  # eligió otra
            ("11", "caja", "1116274616", "KAROL  NATALIA BURGOS BUSTOS", "1116274616"),  # la suya
            ("12", "sinnit", "900123456", "MOTOSHOP CALI", "59312669"),  # empresa
            ("13", None, "59678982", "PAOLA ANDREA OTEGA E", "59678982"),  # escritorio
        ]
        for i, (numero, actor, nitvend, venfven, codemp) in enumerate(facturas, start=1):
            conn.execute(text(
                "INSERT INTO facventas VALUES (:n,'S15','FVP',:f,'222222222','CF',"
                ":nv,:vf,:ce,'C1','F01',100,'B')"
            ), {
                "n": numero, "f": f"2026-12-16 1{i}:00:00",
                "nv": nitvend, "vf": venfven, "ce": codemp,
            })
            if actor:
                conn.execute(text(
                    "INSERT INTO app_doc_journal VALUES (:i,'S15','FVP',:n,'COMMITTED','',"
                    "'motoshop','E01',:a,'r',NULL,NULL,'2026-12-16',NULL)"
                ), {"i": i, "n": int(numero), "a": actor})
    monkeypatch.setattr("motoshop_api.db.engine.get_engine", lambda *a, **k: eng)
    return eng


def test_el_listado_muestra_el_cajero_elegido_y_quien_registro(engine):
    client, _store, _journal = _client(modulos=["erp-invoicing", "pos"], enlace="1116274616")
    _users_cache["sinnit"] = User(
        username="sinnit", display_name="ADMIN SIN NIT", hashed_password="x",
        email="s@t.com", role="admin", source="supabase",
    )
    resp = client.get("/api/pos/sales?fecha=2026-12-16")

    assert resp.status_code == 200, resp.text
    por_numero = {v["numfven"]: v for v in resp.json()["ventas"]}
    assert (por_numero["10"]["cajero"], por_numero["10"]["registro"]) == (
        "PAOLA ANDREA OTEGA E",
        "CAJA PRINCIPAL",
    )
    # Sin cambio de cajero se ve como siempre: el usuario y nada más.
    assert (por_numero["11"]["cajero"], por_numero["11"]["registro"]) == ("CAJA PRINCIPAL", None)
    assert (por_numero["12"]["cajero"], por_numero["12"]["registro"]) == ("ADMIN SIN NIT", None)
    assert por_numero["13"]["origen"] == "SgHermes"
    assert por_numero["13"]["registro"] is None


def test_el_listado_nombra_al_cajero_con_su_usuario_si_tiene(engine):
    """El mismo nombre que imprimió la tirilla."""
    _usuario_app("paola", "PAOLA OTEGA", "59678982")
    client, _store, _journal = _client(modulos=["erp-invoicing", "pos"], enlace="1116274616")
    por_numero = {
        v["numfven"]: v for v in client.get("/api/pos/sales?fecha=2026-12-16").json()["ventas"]
    }

    assert (por_numero["10"]["cajero"], por_numero["10"]["registro"]) == (
        "PAOLA OTEGA",
        "CAJA PRINCIPAL",
    )

"""Clientes desde la caja: ``GET/POST /api/pos/customers``.

- Quien vende (vendedor con ``erp-invoicing``) busca y crea clientes sin el
  módulo de Maestros; el alta escribe en ``terceros`` como SgHermes (código
  DIAN en tipnit, cliente, nombre en mayúsculas, DV sólo para NIT).
- Documento repetido → 409 con ``code: tercero_existe``; datos que faltan →
  422 con los campos del formulario de la caja.
- La búsqueda acepta las palabras en cualquier orden y pone primero el
  documento exacto.

Corre la cadena real de guardas (JWT → matriz de módulos → tenant → rol);
sólo el repositorio y la auditoría son dobles.
"""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.app_writes.repo import FakeAuditRepo, get_audit_repo
from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.journal import FakeJournalRepo
from motoshop_api.erp.masters.repo import FakeMastersStore, FakeTercerosRepo, get_terceros_repo
from motoshop_api.erp.pos.router import router as pos_router
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

_IDEM = "8f0e1c2a-3b4d-4e5f-9a0b-c1d2e3f4a5b6"
_IDEM_2 = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"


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


def _client(store: FakeMastersStore, audit: FakeAuditRepo | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(pos_router, dependencies=[Depends(require_route_module)])
    repo = FakeTercerosRepo(
        store=store, journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo()
    )
    app.dependency_overrides[get_terceros_repo] = lambda: repo
    app.dependency_overrides[get_audit_repo] = lambda: audit or FakeAuditRepo()
    app.dependency_overrides[get_tenant] = lambda: "masvital"
    app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["masvital"]
    return TestClient(app)


def _headers(role: str = "vendedor", modules: tuple[str, ...] = ("pos", "erp-invoicing")) -> dict:
    username = f"{role}1"
    _users_cache[username] = User(
        username=username, hashed_password="x", email=f"{username}@test.com",
        role=role, tenants_allowed=["masvital"], allowed_modules=list(modules),
        source="supabase",
    )
    token = create_access_token(username, role, ["masvital"])
    return {"Authorization": f"Bearer {token}", "X-Tenant": "masvital"}


_CEDULA = {
    "tipnit": "13",
    "nitter": "1085320887",
    "nombres": "lizeth stephania",
    "apellidos": "portilla rosero",
    "telter": "3001234567",
    "dirter": "Calle 18 # 25-94",
    "email": "lizeth@example.com",
}


def test_vendedor_creates_a_customer_like_sghermes():
    store = FakeMastersStore()
    audit = FakeAuditRepo()
    client = _client(store, audit)

    resp = client.post(
        "/api/pos/customers", json=_CEDULA, headers={**_headers(), "Idempotency-Key": _IDEM}
    )

    assert resp.status_code == 201, resp.text
    row = store.terceros["1085320887"]
    assert row["tipnit"] == "13"
    assert row["digter"] == ""  # cédula: SgHermes no exige DV
    assert row["perjur"] == "N"
    assert (row["nomter"], row["nomter2"]) == ("LIZETH", "STEPHANIA")
    assert (row["apeter"], row["apeter2"]) == ("PORTILLA", "ROSERO")
    assert row["nomcom"] == "LIZETH STEPHANIA PORTILLA ROSERO"
    assert row["dirter"] == "CALLE 18 # 25-94"
    assert row["cliter"] == "SI"
    assert row["inater"] == "NO"
    assert row["cupblo"] == "R"
    assert row["corele"] == "lizeth@example.com"
    assert resp.json()["nomcom"] == "LIZETH STEPHANIA PORTILLA ROSERO"
    assert audit.logs[0]["target_id"] == "1085320887"


def test_nit_gets_its_verification_digit_and_razon_social_is_juridica():
    store = FakeMastersStore()
    client = _client(store)

    resp = client.post(
        "/api/pos/customers",
        json={
            "tipnit": "31", "nitter": "900123456", "razsoc": "Distribuidora Andina SAS",
            "telter": "6024441122", "dirter": "Av 6N # 23-50",
        },
        headers={**_headers(), "Idempotency-Key": _IDEM},
    )

    assert resp.status_code == 201, resp.text
    row = store.terceros["900123456"]
    assert row["tipnit"] == "31"
    assert row["digter"] == "8"
    assert row["perjur"] == "J"
    assert row["nomcom"] == "DISTRIBUIDORA ANDINA SAS"


def test_existing_document_is_409_with_code():
    store = FakeMastersStore()
    client = _client(store)
    headers = _headers()
    first = client.post(
        "/api/pos/customers", json=_CEDULA, headers={**headers, "Idempotency-Key": _IDEM}
    )
    assert first.status_code == 201

    again = client.post(
        "/api/pos/customers", json=_CEDULA, headers={**headers, "Idempotency-Key": _IDEM_2}
    )

    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "tercero_existe"


def test_missing_data_is_422_with_the_cash_form_fields():
    client = _client(FakeMastersStore())

    resp = client.post(
        "/api/pos/customers",
        json={"tipnit": "13", "nitter": "1085320887"},
        headers={**_headers(), "Idempotency-Key": _IDEM},
    )

    assert resp.status_code == 422
    fields = resp.json()["detail"]["fields"]
    assert set(fields) == {"nombres", "dirter", "telter"}


def test_without_invoicing_module_it_is_403():
    client = _client(FakeMastersStore())
    resp = client.post(
        "/api/pos/customers",
        json=_CEDULA,
        headers={**_headers(modules=("ventas-summary",)), "Idempotency-Key": _IDEM},
    )
    assert resp.status_code == 403


def _seed(store: FakeMastersStore) -> None:
    for nitter, nomcom in (
        ("1085320887", "LIZETH STEPHANIA PORTILLA ROSERO"),
        ("10853208", "CARLOS PEREZ"),
        ("12963457", "FRANCISCO JAVIER PORTILLA ERAZO"),
        ("222222222", "CONSUMIDOR FINAL"),
    ):
        store.terceros[nitter] = {
            "nitter": nitter, "tipnit": "13", "nomcom": nomcom, "dirter": "",
            "telter": "", "cupblo": "R", "inater": "NO",
        }


def test_search_matches_words_in_any_order():
    store = FakeMastersStore()
    _seed(store)
    client = _client(store)

    resp = client.get(
        "/api/pos/customers", params={"search": "portilla lizeth"}, headers=_headers()
    )

    assert resp.status_code == 200
    assert [r["nitter"] for r in resp.json()] == ["1085320887"]


def test_search_puts_the_exact_document_first():
    store = FakeMastersStore()
    _seed(store)
    client = _client(store)

    resp = client.get("/api/pos/customers", params={"search": "10853208"}, headers=_headers())

    assert [r["nitter"] for r in resp.json()] == ["10853208", "1085320887"]


def test_empty_search_returns_nothing():
    client = _client(FakeMastersStore())
    resp = client.get("/api/pos/customers", params={"search": "  "}, headers=_headers())
    assert resp.json() == []

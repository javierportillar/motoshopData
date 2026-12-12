"""Node ownership guard: a PC never serves another business' live ERP data.

Each business runs its own API on its own PC against its own SgHermes MySQL.
When a node blips, the frontend proxy falls back to the other business' PC;
before this guard that PC answered ERP reads from ITS database under the
other business' name (MasVital's POS listed MotoShop's sales, 2026-12-12).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.config import settings
from motoshop_api.erp.guards import (
    CODIGO_TENANT_NO_SERVIDO,
    exigir_nodo_del_tenant,
    require_erp_tenant,
    require_tenant_node,
    tenant_del_nodo,
)
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache

_TENANTS_YAML = Path(__file__).resolve().parents[1] / "tenants.yaml"

CONFIGS = {
    "motoshop": TenantErpConfig(enabled=True, empresa="E01", database="motoshop2024"),
    "masvital": TenantErpConfig(enabled=True, empresa="E01", database="masvital"),
}


def _tenant(tenant_id: str, database: str) -> Tenant:
    tenant = Tenant(
        id=tenant_id,
        nombre=tenant_id.title(),
        r2_object_key=f"{tenant_id}_gold.duckdb",
        local_db_path=f"/tmp/{tenant_id}_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01", database=database)
    return tenant


@pytest.fixture(autouse=True)
def _tenants():
    _tenants_cache.clear()
    _tenants_cache["motoshop"] = _tenant("motoshop", "motoshop2024")
    _tenants_cache["masvital"] = _tenant("masvital", "masvital")
    yield
    _tenants_cache.clear()
    _users_cache.clear()


@pytest.fixture
def nodo_motoshop(monkeypatch):
    """A real (non-test) process connected to MotoShop's database."""
    monkeypatch.setattr(settings, "env", "dev")
    monkeypatch.setattr(settings, "mysql_database", "motoshop2024")
    monkeypatch.delenv("RENDER", raising=False)


# ─── who owns this node ────────────────────────────────────────


def test_node_tenant_is_the_business_that_claims_the_database():
    assert tenant_del_nodo("motoshop2024", CONFIGS) == "motoshop"
    assert tenant_del_nodo("masvital", CONFIGS) == "masvital"


def test_node_tenant_ignores_case_and_spaces():
    assert tenant_del_nodo("  MotoShop2024 ", CONFIGS) == "motoshop"


def test_unknown_or_empty_database_means_cannot_tell():
    assert tenant_del_nodo("otra_base", CONFIGS) is None
    assert tenant_del_nodo("", CONFIGS) is None


def test_database_claimed_twice_means_cannot_tell():
    configs = {
        "a": TenantErpConfig(enabled=True, database="compartida"),
        "b": TenantErpConfig(enabled=True, database="compartida"),
    }
    assert tenant_del_nodo("compartida", configs) is None


def test_tenants_without_database_never_claim_a_node():
    configs = {"a": TenantErpConfig(enabled=True), "b": TenantErpConfig(enabled=True)}
    assert tenant_del_nodo("", configs) is None
    assert tenant_del_nodo("motoshop2024", configs) is None


# ─── the guard ─────────────────────────────────────────────────


def test_guard_lets_the_owner_through():
    exigir_nodo_del_tenant(
        "motoshop", base_del_nodo="motoshop2024", configs=CONFIGS, activa=True
    )


def test_guard_rejects_another_business_with_retryable_503():
    with pytest.raises(Exception) as exc:
        exigir_nodo_del_tenant(
            "masvital", base_del_nodo="motoshop2024", configs=CONFIGS, activa=True
        )
    assert exc.value.status_code == 503
    detail = exc.value.detail
    assert detail["code"] == CODIGO_TENANT_NO_SERVIDO
    assert detail["error_codigo"] == CODIGO_TENANT_NO_SERVIDO
    assert detail["retryable"] is True
    assert detail["tenant_del_nodo"] == "motoshop"
    assert "masvital" in detail["message"]


def test_guard_fails_open_when_the_node_cannot_be_identified():
    """A database name nobody claims must never block a legitimate node."""
    exigir_nodo_del_tenant(
        "masvital", base_del_nodo="nombre_inesperado", configs=CONFIGS, activa=True
    )


def test_guard_is_off_when_inactive():
    exigir_nodo_del_tenant(
        "masvital", base_del_nodo="motoshop2024", configs=CONFIGS, activa=False
    )


def test_guard_is_off_in_the_hermetic_suite():
    # conftest sets ENV=test and the default database is motoshop2024:
    # masvital ERP tests on fakes must keep working.
    assert settings.env == "test"
    exigir_nodo_del_tenant("masvital")


def test_guard_is_off_on_render(nodo_motoshop, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    exigir_nodo_del_tenant("masvital")


# ─── wired into the ERP tenant gate ────────────────────────────


def test_erp_tenant_gate_rejects_the_other_business_on_a_real_node(nodo_motoshop):
    with pytest.raises(Exception) as exc:
        asyncio.run(require_erp_tenant(tenant_id="masvital"))
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == CODIGO_TENANT_NO_SERVIDO


def test_erp_tenant_gate_serves_its_own_business_on_a_real_node(nodo_motoshop):
    tenant = asyncio.run(require_erp_tenant(tenant_id="motoshop"))
    assert tenant.id == "motoshop"


def test_router_dependency_returns_json_503_over_http(nodo_motoshop):
    app = FastAPI()

    @app.get("/probe")
    def probe(tenant_id: str = Depends(require_tenant_node)) -> dict:
        return {"tenant": tenant_id}

    _users_cache["cajero"] = User(
        username="cajero",
        hashed_password="x",
        email="cajero@test.com",
        role="vendedor",
        tenants_allowed=["motoshop", "masvital"],
        allowed_modules=["pos"],
        source="supabase",
    )
    token = create_access_token("cajero", "vendedor", ["motoshop", "masvital"])
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {token}"}

    propio = client.get("/probe", headers={**auth, "X-Tenant": "motoshop"})
    assert propio.status_code == 200, propio.text
    assert propio.json() == {"tenant": "motoshop"}

    ajeno = client.get("/probe", headers={**auth, "X-Tenant": "masvital"})
    assert ajeno.status_code == 503
    assert ajeno.json()["detail"]["code"] == CODIGO_TENANT_NO_SERVIDO


def test_legacy_erp_router_carries_the_node_guard():
    from motoshop_api.erp.router import router

    calls = [dependency.dependency for dependency in router.dependencies]
    assert require_tenant_node in calls


# ─── production config ─────────────────────────────────────────


def test_tenants_yaml_names_each_business_database():
    from motoshop_api import tenants as tenants_module

    tenants_module.load_tenants(_TENANTS_YAML)
    try:
        motoshop = tenants_module.get_tenant_config("motoshop")
        masvital = tenants_module.get_tenant_config("masvital")
        assert motoshop.erp.database == "motoshop2024"
        assert masvital.erp.database == "masvital"
    finally:
        _tenants_cache.clear()

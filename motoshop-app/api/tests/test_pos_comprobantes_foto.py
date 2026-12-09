"""Tests de carga, listado y lectura de fotos opcionales de comprobantes POS."""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.erp.pos.comprobantes_foto import (
    FakeComprobantesFotoRepo,
    get_comprobantes_foto_repo,
)
from motoshop_api.erp.pos.router import router as pos_router
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache


@pytest.fixture(autouse=True)
def _seed_tenant():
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


def _client():
    app = FastAPI()
    app.include_router(
        pos_router, prefix="", dependencies=[Depends(require_route_module)]
    )
    repo = FakeComprobantesFotoRepo()
    app.dependency_overrides[get_comprobantes_foto_repo] = lambda: repo
    app.dependency_overrides[get_tenant] = lambda: "motoshop"
    app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["motoshop"]
    user = User(
        username="cajero1",
        hashed_password="x",
        email="cajero1@test.com",
        role="vendedor",
        tenants_allowed=["motoshop"],
        allowed_modules=["erp-invoicing", "pos", "ventas-summary"],
        source="supabase",
    )
    _users_cache["cajero1"] = user
    app.dependency_overrides[get_current_user] = lambda: user
    token = create_access_token("cajero1", "vendedor", ["motoshop"])
    headers = {"Authorization": f"Bearer {token}", "X-Tenant": "motoshop"}
    return TestClient(app), repo, headers


def test_subir_listar_y_obtener_foto_comprobante():
    client, _repo, headers = _client()

    up = client.post(
        "/api/pos/sales/S15/4801/comprobante-foto?fecha=2026-12-09",
        headers={**headers, "Content-Type": "image/jpeg"},
        content=b"\xff\xd8\xff\xe0FAKEJPEG",
    )
    assert up.status_code == 201, up.text
    assert up.json() == {
        "ok": True,
        "cod_clase": "S15",
        "num_documento": "4801",
        "fecha": "2026-12-09",
        "content_type": "image/jpeg",
    }

    listed = client.get(
        "/api/pos/comprobantes-foto?fecha=2026-12-09", headers=headers
    )
    assert listed.status_code == 200
    assert listed.json() == {
        "fecha": "2026-12-09",
        "fotos": [
            {"cod_clase": "S15", "num_documento": "4801", "fecha": "2026-12-09"}
        ],
    }

    got = client.get(
        "/api/pos/sales/S15/4801/comprobante-foto?fecha=2026-12-09", headers=headers
    )
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/jpeg"
    assert got.content == b"\xff\xd8\xff\xe0FAKEJPEG"


def test_rechaza_formato_no_imagen_y_devuelve_404_si_no_hay_foto():
    client, _repo, headers = _client()

    bad = client.post(
        "/api/pos/sales/S15/4801/comprobante-foto?fecha=2026-12-09",
        headers={**headers, "Content-Type": "application/pdf"},
        content=b"%PDF-1.4",
    )
    assert bad.status_code == 415

    missing = client.get(
        "/api/pos/sales/S15/9999/comprobante-foto?fecha=2026-12-09", headers=headers
    )
    assert missing.status_code == 404

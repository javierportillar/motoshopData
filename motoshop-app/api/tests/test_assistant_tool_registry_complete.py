"""Toda tool declarada debe poder ejecutarse en producción.

Regresión: get_listado_productos, get_proveedores_resumen,
get_clientes_recurrentes y get_estado_pipeline (v2, 2026-12-16) estaban en
TOOL_DEFINITIONS pero no en PUBLIC_TOOL_NAMES ni en ASSISTANT_TOOL_DOMAINS:
el ejecutor las rechazaba ("Tool not allowed") y con usuario autenticado
ni siquiera se ofrecían al modelo. Las pruebas llamaban los métodos directo.
"""

from motoshop_api.auth.module_access import (
    ASSISTANT_DOMAIN_MODULES,
    ASSISTANT_TOOL_DOMAINS,
    assistant_tool_allowed,
)
from motoshop_api.llm.tools import PUBLIC_TOOL_NAMES, TOOL_DEFINITIONS, ToolExecutor


def _names():
    return [d["function"]["name"] for d in TOOL_DEFINITIONS]


def test_every_declared_tool_is_public_and_has_a_domain():
    missing_public = [n for n in _names() if n not in PUBLIC_TOOL_NAMES]
    missing_domain = [n for n in _names() if n not in ASSISTANT_TOOL_DOMAINS]
    assert missing_public == []
    assert missing_domain == []


def test_admin_with_every_domain_can_use_every_declared_tool():
    domains = set(ASSISTANT_DOMAIN_MODULES)
    assert [n for n in _names() if not assistant_tool_allowed(n, domains)] == []


def test_v2_tools_are_dispatched_by_run(tmp_path):
    import duckdb

    db = tmp_path / "t.duckdb"
    duckdb.connect(str(db)).close()
    executor = ToolExecutor(tenant="motoshop", duckdb_path=str(db))
    for name in ("get_listado_productos", "get_proveedores_resumen",
                 "get_clientes_recurrentes", "get_estado_pipeline"):
        assert name in executor._allowed_tools, name

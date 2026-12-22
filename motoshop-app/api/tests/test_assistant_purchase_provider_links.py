from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.tenant_dep import TenantContext, get_tenant, get_tenant_context
from motoshop_api.auth.users import User
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.registry import resolve_entity_ref, resolve_supplier_refs
from motoshop_api.main import app
from motoshop_api.metrics.router import get_purchase_profile_repo


@dataclass
class TenantDatabases:
    paths: dict[str, Path]
    connections: dict[str, duckdb.DuckDBPyConnection]

    def close(self) -> None:
        for connection in self.connections.values():
            connection.close()
        self.connections.clear()


class _LeasedCursor:
    """Model the production proxy, which closes a lease after fetching rows."""

    def __init__(self, connection: duckdb.DuckDBPyConnection) -> None:
        self._cursor = connection.cursor()
        self._closed = False

    def execute(self, query: str, parameters: list | None = None) -> _LeasedCursor:
        if self._closed:
            raise RuntimeError("leased cursor is closed")
        if parameters is None:
            self._cursor.execute(query)
        else:
            self._cursor.execute(query, parameters)
        return self

    def fetchone(self):
        try:
            return self._cursor.fetchone()
        finally:
            self.close()

    def fetchall(self):
        try:
            return self._cursor.fetchall()
        finally:
            self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._cursor.close()


class _LeasedConnection:
    def __init__(self, connection: duckdb.DuckDBPyConnection) -> None:
        self._connection = connection

    def cursor(self) -> _LeasedCursor:
        return _LeasedCursor(self._connection)

    def execute(self, query: str, parameters: list | None = None) -> _LeasedCursor:
        return self.cursor().execute(query, parameters)


@pytest.fixture
def tenant_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TenantDatabases:
    paths = {tenant: tmp_path / f"{tenant}.duckdb" for tenant in ("motoshop", "masvital")}
    for tenant, path in paths.items():
        with duckdb.connect(str(path)) as connection:
            connection.execute(
                """
                CREATE TABLE silver_fact_compras (
                    business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                    nit_proveedor VARCHAR, nombre_proveedor VARCHAR, total_factura DOUBLE,
                    estado_documento VARCHAR
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE silver_fact_compras_detalle (
                    cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                    costo_producto DOUBLE, total_detalle DOUBLE, num_documento VARCHAR,
                    cod_clase VARCHAR, nombre_detalle VARCHAR, valor_unitario DOUBLE
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE silver_dim_producto (
                    cod_producto VARCHAR, nombre_producto VARCHAR
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE silver_fact_ventas (
                    business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                    estado_documento VARCHAR
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE silver_fact_ventas_detalle (
                    cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                    total_detalle DOUBLE, costo_producto DOUBLE, num_documento VARCHAR,
                    cod_clase VARCHAR
                )
                """
            )
            if tenant == "motoshop":
                connection.executemany(
                    "INSERT INTO silver_dim_producto VALUES (?, ?)",
                    [
                        ("SKU-1", "Alpha part"),
                        ("SKU-2", "Beta part"),
                        ("SKU-3", "Gamma part"),
                        ("SKU-4", "Delta part"),
                    ],
                )
                connection.executemany(
                    "INSERT INTO silver_fact_compras VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("2026-01-02", "55", "FC", "900111111-1", "Shared Supplier", 100, "B"),
                        ("2026-01-02", "55", "NC", "900222222-2", "Shared Supplier", 75, "B"),
                        ("2026-01-03", "55", "NC", "900111111-1", "Shared Supplier", 200, "B"),
                        ("2026-01-04", "77", "FC", "900111111-1", "Shared Supplier", 50, "B"),
                        ("2026-01-05", "100", "FC", "900111111-1", "Shared Supplier", 0, "B"),
                        ("2026-02-01", "55", "FC", "900222222-2", "Shared Supplier", 400, "B"),
                        ("2026-02-02", "88", "FC", "900111111-1", "Shared Supplier", 500, "A"),
                        ("2026-02-03", "99", "FC", "900222222-2", "Shared Supplier", 300, "B"),
                        ("2026-02-04", "89", "FC", "900333333-3", "Canceled Supplier", 600, "A"),
                        ("2026-05-01", "A/55", "FC/WEB", "900222222-2", "Shared Supplier", 10, "B"),
                    ],
                )
                connection.executemany(
                    "INSERT INTO silver_fact_compras_detalle VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("SKU-1", "2026-01-02", 2, 10, 80, "55", "FC", "Alpha part", 40),
                        ("SKU-1", "2026-01-03", 1, 10, 40, "55", "NC", "Alpha part", 40),
                        ("SKU-3", "2026-01-04", 5, 20, 150, "77", "FC", "Gamma part", 30),
                        ("SKU-4", "2026-01-05", 1, 0, 0, "100", "FC", "Delta part", 0),
                        ("SKU-2", "2026-02-01", 2, 50, 200, "55", "FC", "Beta part", 100),
                        ("SKU-1", "2026-02-02", 20, 999, 1000, "88", "FC", "Alpha part", 50),
                        ("SKU-2", "2026-02-03", 1, 50, 100, "99", "FC", "Beta part", 100),
                    ],
                )
                connection.executemany(
                    "INSERT INTO silver_fact_ventas VALUES (?, ?, ?, ?)",
                    [
                        ("2026-03-01", "V-1", "FV", "B"),
                        ("2026-03-01", "V-2", "FV", "B"),
                        ("2026-03-02", "V-CANCEL", "FV", "A"),
                        ("2026-03-03", "V-3", "FV", "B"),
                    ],
                )
                connection.executemany(
                    "INSERT INTO silver_fact_ventas_detalle VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("SKU-1", "2026-03-01", 2, 100, 10, "V-1", "FV"),
                        ("SKU-2", "2026-03-01", 2, 200, 50, "V-2", "FV"),
                        ("SKU-1", "2026-03-02", 20, 5000, 0, "V-CANCEL", "FV"),
                        ("SKU-4", "2026-03-03", 1, 50, 0, "V-3", "FV"),
                    ],
                )
            else:
                connection.execute(
                    "INSERT INTO silver_fact_compras VALUES "
                    "('2026-01-05', '55', 'FC', '800111111-1', 'Other tenant supplier', 10, 'B')"
                )
                connection.execute(
                    "INSERT INTO silver_fact_compras_detalle VALUES "
                    "('OTHER-SKU', '2026-01-05', 1, 1, 1, '55', 'FC', 'Other item', 1)"
                )

    connections: dict[str, duckdb.DuckDBPyConnection] = {}

    def shared_connection(path: str | Path):
        key = str(path)
        if key not in connections:
            connections[key] = duckdb.connect(key, read_only=True)
        return connections[key]

    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb._make_db_path",
        lambda tenant: paths[tenant],
    )
    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb.get_shared_connection", shared_connection
    )
    result = TenantDatabases(paths, connections)
    yield result
    result.close()


def _como_compras_reales(db_path: Path) -> None:
    """Pasa la clase de prueba FC a S18, la única que el tablero cuenta como compra.

    La fixture compartida usa FC/NC porque las herramientas del asistente
    resuelven documentos con cualquier clase. Las consultas de Movimientos →
    Compras solo cuentan S18 no anulada: aquí NC hace de documento que no es
    compra (como la cotización S09 de SgHermes).
    """
    with duckdb.connect(str(db_path)) as connection:
        for tabla in ("silver_fact_compras", "silver_fact_compras_detalle"):
            connection.execute(f"UPDATE {tabla} SET cod_clase = 'S18' WHERE cod_clase = 'FC'")


def _context(tenant: str = "motoshop", *domains: str) -> TenantContext:
    return TenantContext(tenant, "ana", "vendedor", True, frozenset(domains or ("purchases",)))


def test_only_known_structured_purchase_tool_results_create_reference_candidates() -> None:
    from motoshop_api.llm.qa_chat import _persisted_entity_candidates, _tool_entity_candidates

    structured = {
        "compras": [
            {
                "fecha": "2026-01-02",
                "cod_clase": "FC",
                "num_documento": "55",
                "nit_proveedor": "900111111-1",
                "proveedor": "Shared Supplier",
                "total_factura": 55,
            }
        ]
    }

    candidates = _tool_entity_candidates("get_compras_recientes", structured)

    assert {(item["entity_type"], item["entity_id"]) for item in candidates} == {
        ("purchase_document", "2026-01-02|FC|55"),
        ("supplier", "900111111-1"),
    }
    assert _tool_entity_candidates("get_kpis_today", structured) == []
    assert _tool_entity_candidates("get_detalle_compra", {"compra": {"num_documento": "55"}}) == []
    assert _persisted_entity_candidates({
        "entity_refs": [{"entity_type": "purchase_document", "entity_id": "2026-01-02|FC|55"}],
        "tools_used": ["get_kpis_today"],
    }) == []


def test_purchase_tools_preserve_document_class_and_exact_detail_identity(
    tenant_databases: TenantDatabases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motoshop_api.llm import tools as tools_module
    from motoshop_api.llm.tools import ToolExecutor

    connection = duckdb.connect(str(tenant_databases.paths["motoshop"]), read_only=True)
    monkeypatch.setattr(tools_module, "get_shared_connection", lambda _path: connection)
    executor = ToolExecutor(
        duckdb_path=str(tenant_databases.paths["motoshop"]), tenant="motoshop"
    )

    latest = executor.get_ultima_compra()
    recent = executor.get_compras_recientes()
    by_supplier = executor.buscar_compras_por_proveedor("Shared Supplier")
    detail = executor.get_detalle_compra("55", fecha="2026-01-02", cod_clase="FC")

    assert latest["cod_clase"] == "FC/WEB"
    assert all("cod_clase" in item for item in recent["compras"])
    assert all("cod_clase" in item for item in by_supplier["compras"])
    assert detail["compra"]["cod_clase"] == "FC"
    assert detail["compra"]["fecha"] == "2026-01-02"
    ambiguous = executor.get_detalle_compra("55")
    assert ambiguous["ambiguo"] is True
    assert "Indicá la fecha y el código de clase" in ambiguous["error"]
    connection.close()


def test_purchase_reference_requires_explicit_document_mention_and_rejects_amounts(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import (
        _entity_candidates_mentioned_in_text,
        _tool_entity_candidates,
    )

    candidates = _tool_entity_candidates(
        "get_ultima_compra",
        {
            "fecha": "2026-01-04",
            "cod_clase": "FC",
            "num_documento": "77",
            "nit_proveedor": "900111111-1",
            "proveedor": "Shared Supplier",
            "total_factura": 77,
        },
    )
    purchase = next(item for item in candidates if item["entity_type"] == "purchase_document")

    assert _entity_candidates_mentioned_in_text("Total: $77 COP", [purchase], _context()) == []
    assert _entity_candidates_mentioned_in_text(
        "La factura sumó $77 COP.", [purchase], _context()
    ) == []
    assert _entity_candidates_mentioned_in_text(
        "La factura 77 fue recibida.", [purchase], _context()
    ) == [purchase]


def test_exact_purchase_resolution_preserves_date_class_and_encodes_route(
    tenant_databases: TenantDatabases,
) -> None:
    ref = resolve_entity_ref(
        _context(),
        entity_type="purchase_document",
        entity_id="2026-01-02|FC|55",
        label="untrusted label",
        domain="purchases",
        route_key="purchase_document",
    )

    assert ref.entity_id == "2026-01-02|FC|55"
    assert ref.href == "/dashboards/compras/dia/2026-01-02/documento/55?cod_clase=FC"
    duplicate_number = resolve_entity_ref(
        _context(),
        entity_type="purchase_document",
        entity_id="2026-01-03|NC|55",
        label="55",
        domain="purchases",
        route_key="purchase_document",
    )
    assert duplicate_number.href.endswith("/documento/55?cod_clase=NC")
    same_date_different_class = resolve_entity_ref(
        _context(),
        entity_type="purchase_document",
        entity_id="2026-01-02|NC|55",
        label="55",
        domain="purchases",
        route_key="purchase_document",
    )
    assert same_date_different_class.href.endswith("/documento/55?cod_clase=NC")
    encoded = resolve_entity_ref(
        _context(),
        entity_type="purchase_document",
        entity_id="2026-05-01|FC/WEB|A/55",
        label="A/55",
        domain="purchases",
        route_key="purchase_document",
    )
    assert encoded.href == (
        "/dashboards/compras/dia/2026-05-01/documento/A%2F55?cod_clase=FC%2FWEB"
    )


def test_purchase_and_supplier_refs_resolve_in_bounded_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import motoshop_api.llm.registry as registry

    context = _context()
    calls: list[tuple[str, list[str]]] = []

    def fake_rows(_context, sql: str, parameters: list[str]):
        calls.append((sql, parameters))
        if "COUNT(*) AS exact_rows" in sql:
            return [
                ("2026-01-02", "FC", "55", 1),
                ("2026-01-03", "NC", "55", 1),
            ]
        if "COUNT(DISTINCT TRIM(nit_proveedor))" in sql:
            return [("supplier one", 1), ("supplier two", 1)]
        return [("900111111-1", "Supplier One"), ("900222222-2", "Supplier Two")]

    monkeypatch.setattr(registry, "_purchase_cursor_rows", fake_rows)

    purchases = registry.resolve_purchase_document_refs(
        context,
        ["2026-01-02|FC|55", "2026-01-03|NC|55"],
    )
    assert len(purchases) == 2
    assert len(calls) == 1
    assert len(calls[0][1]) == 6

    calls.clear()
    suppliers = registry.resolve_supplier_refs(context, ["900111111-1", "900222222-2"])
    assert [ref.entity_id for ref in suppliers] == ["900111111-1", "900222222-2"]
    assert len(calls) == 2
    assert calls[0][1] == ["900111111-1", "900222222-2"]
    assert calls[1][1] == ["supplier one", "supplier two"]


def test_monthly_purchase_ranking_and_list_keep_provider_filter_and_exact_invoice_identity(
    tenant_databases: TenantDatabases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motoshop_api.llm import tools as tools_module
    from motoshop_api.llm.tools import ToolExecutor

    path = tenant_databases.paths["motoshop"]
    with duckdb.connect(str(path)) as connection:
        connection.executemany(
            "INSERT INTO silver_fact_compras VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("2026-08-10", "150", "FC", "900111111-1", "Shared Supplier", 200, "B"),
                ("2026-08-11", "151", "FC", "900444444-4", "MILIS MARKET", 800, "B"),
                ("2026-08-20", "152", "FC", "900555555-5", "MILIS WHOLESALE", 400, "B"),
                ("2026-08-21", "153", "FC", "900555555-5", "MILIS WHOLESALE", 9000, "A"),
                ("2026-08-22", "154", "FC", "900555555-5", "MILIS WHOLESALE", 700, "B"),
                ("2026-08-22", "154", "FC", "900555555-5", "MILIS WHOLESALE", 700, "B"),
            ],
        )
    connection = duckdb.connect(str(path), read_only=True)
    monkeypatch.setattr(
        tools_module, "get_shared_connection", lambda _path: _LeasedConnection(connection)
    )
    executor = ToolExecutor(duckdb_path=str(path), tenant="motoshop")
    period = [{"date_from": "2026-08-01", "date_to": "2026-08-31"}]

    ranking = executor.get_top_compras_periodos(
        periods=period, limit=3, supplier_query="MILIS"
    )
    literal_wildcard = executor.get_top_compras_periodos(
        periods=period, limit=3, supplier_query="%"
    )
    invoice_list = executor.get_compras_periodo(
        periods=period, view="list", limit=2, page=1
    )
    next_page = executor.get_compras_periodo(
        periods=period, view="list", limit=2, page=2
    )
    summary = executor.get_compras_periodo(periods=period, view="summary")

    assert [row["num_documento"] for row in ranking["compras"]] == ["151", "152"]
    assert literal_wildcard["compras"] == []
    assert [row["num_documento"] for row in invoice_list["compras"]] == ["152", "151"]
    assert [row["num_documento"] for row in next_page["compras"]] == ["150"]
    assert summary["period_results"][0]["invoice_count"] == 3
    assert summary["period_results"][0]["total_compras"] == 1400
    assert summary["compras"] == []
    connection.close()


def test_purchase_period_tool_failure_never_returns_recent_invoices_as_a_substitute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motoshop_api.llm import tools as tools_module
    from motoshop_api.llm.tools import ToolExecutor

    connection = duckdb.connect(":memory:")
    monkeypatch.setattr(tools_module, "get_shared_connection", lambda _path: connection)
    executor = ToolExecutor(duckdb_path=":memory:", tenant="motoshop")

    result = executor.get_compras_periodo(
        periods=[{"date_from": "2026-08-01", "date_to": "2026-08-31"}],
        view="list",
    )

    assert result["status"] == "unavailable"
    assert result["compras"] == []
    assert "no voy a reemplazarla por compras recientes" in result["respuesta_fallback"].casefold()
    assert result["sources"][0]["status"] == "failed"
    connection.close()


@pytest.mark.parametrize(
    "document_label",
    ["Factura 77", "Documento: 77", "Comprobante Nro. 77", "Doc. 77"],
)
def test_purchase_document_labels_support_common_visible_formats(
    tenant_databases: TenantDatabases, document_label: str
) -> None:
    from motoshop_api.llm.registry import purchase_document_ref_mentioned

    assert purchase_document_ref_mentioned(
        _context(), document_label, "2026-01-04|FC|77"
    )


@pytest.mark.parametrize(
    "entity_id",
    ["2026-02-02|FC|88", "2026-01-01|FC|55", "2026-01-02|FC|missing"],
)
def test_canceled_or_missing_purchase_documents_do_not_resolve(
    tenant_databases: TenantDatabases, entity_id: str
) -> None:
    with pytest.raises(LookupError):
        resolve_entity_ref(
            _context(),
            entity_type="purchase_document",
            entity_id=entity_id,
            label="55",
            domain="purchases",
            route_key="purchase_document",
        )


def test_purchase_reference_rejects_malformed_identity_and_denied_access(
    tenant_databases: TenantDatabases,
) -> None:
    with pytest.raises(ValueError, match="invalid_entity_reference"):
        resolve_entity_ref(
            _context(),
            entity_type="purchase_document",
            entity_id="55",
            label="55",
            domain="purchases",
            route_key="purchase_document",
        )


def test_history_purchase_backfill_requires_structured_source_and_exact_visible_identity(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.registry import resolve_purchase_refs_in_messages

    context = _context("motoshop", "purchases")
    rows = resolve_purchase_refs_in_messages(
        context,
        [
            "La última compra fue el 2 de enero de 2026. Documento: 55. Clase: FC. "
            "Proveedor: Shared Supplier (NIT 900111111-1).",
            "Documento: 55. Proveedor: NIT 900111111-1.",
            "Documento: $77 COP; NIT 999999999-9.",
        ],
    )

    assert {(ref.entity_type, ref.entity_id) for ref in rows[0]} == {
        ("purchase_document", "2026-01-02|FC|55"),
        ("supplier", "900111111-1"),
    }
    # The reused number is ambiguous without visible date/class; the NIT is still tenant-verified.
    assert [(ref.entity_type, ref.entity_id) for ref in rows[1]] == [
        ("supplier", "900111111-1")
    ]
    assert 2 not in rows


@pytest.mark.parametrize("document_label", ["Doc. 77", "Comprobante Nro. 77"])
def test_history_purchase_backfill_accepts_common_document_labels(
    tenant_databases: TenantDatabases, document_label: str
) -> None:
    from motoshop_api.llm.registry import resolve_purchase_refs_in_messages

    rows = resolve_purchase_refs_in_messages(
        _context("motoshop", "purchases"),
        [f"{document_label}. Proveedor: Shared Supplier (NIT 900111111-1)."],
    )

    assert {(ref.entity_type, ref.entity_id) for ref in rows[0]} == {
        ("purchase_document", "2026-01-04|FC|77"),
        ("supplier", "900111111-1"),
    }


def test_history_purchase_backfill_does_not_link_hidden_markdown_destination(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.registry import resolve_purchase_refs_in_messages

    rows = resolve_purchase_refs_in_messages(
        _context("motoshop", "purchases"),
        ["Total $77 [documento](/dashboards/compras/dia/2026-01-04/documento/77?cod_clase=FC)"],
    )

    assert rows == {}
    with pytest.raises(PermissionError, match="entity_destination_denied"):
        resolve_entity_ref(
            _context("motoshop", "sales"),
            entity_type="purchase_document",
            entity_id="2026-01-02|FC|55",
            label="55",
            domain="purchases",
            route_key="purchase_document",
        )


def test_supplier_names_are_canonical_and_shared_names_are_not_linkable(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import (
        _entity_candidates_mentioned_in_text,
        _entity_references,
        _tool_entity_candidates,
    )
    from motoshop_api.llm.registry import supplier_ref_mentioned

    context = _context()
    refs = resolve_supplier_refs(context, ["900111111-1", "900222222-2"])
    by_nit = {ref.entity_id: ref for ref in refs}

    assert by_nit["900111111-1"].label == "Shared Supplier"
    assert by_nit["900111111-1"].label_is_unique is False
    assert not supplier_ref_mentioned("Shared Supplier", by_nit["900111111-1"])
    assert supplier_ref_mentioned("NIT 900111111-1", by_nit["900111111-1"])
    assert by_nit["900111111-1"].href == "/dashboards/proveedores/900111111-1"

    candidates = _tool_entity_candidates(
        "get_ultima_compra",
        {
            "fecha": "2026-01-02",
            "cod_clase": "FC",
            "num_documento": "55",
            "nit_proveedor": "900111111-1",
            "proveedor": "Shared Supplier",
        },
    )
    supplier_candidate = next(item for item in candidates if item["entity_type"] == "supplier")
    name_match = _entity_candidates_mentioned_in_text(
        "Proveedor Shared Supplier", [supplier_candidate], context
    )
    assert _entity_references(
        name_match,
        "motoshop",
        "ana",
        context,
        visible_text="Proveedor Shared Supplier",
    ) == []
    nit_match = _entity_candidates_mentioned_in_text(
        "Proveedor NIT 900111111-1", [supplier_candidate], context
    )
    resolved = _entity_references(
        nit_match,
        "motoshop",
        "ana",
        context,
        visible_text="Proveedor NIT 900111111-1",
    )
    assert resolved[0]["entity_id"] == "900111111-1"


def test_purchase_resolution_is_tenant_scoped_and_permission_checked(
    tenant_databases: TenantDatabases,
) -> None:
    with pytest.raises(LookupError):
        resolve_entity_ref(
            _context("masvital"),
            entity_type="purchase_document",
            entity_id="2026-01-02|FC|55",
            label="55",
            domain="purchases",
            route_key="purchase_document",
        )
    with pytest.raises(LookupError):
        resolve_entity_ref(
            _context("motoshop"),
            entity_type="supplier",
            entity_id="800111111-1",
            label="Other tenant supplier",
            domain="purchases",
            route_key="supplier",
        )
    with pytest.raises(PermissionError):
        resolve_entity_ref(
            _context("motoshop", "sales"),
            entity_type="supplier",
            entity_id="900111111-1",
            label="Shared Supplier",
            domain="purchases",
            route_key="supplier",
        )


def test_persisted_retry_revalidates_purchase_reference_and_current_access(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    context = _context()
    ref = resolve_entity_ref(
        context,
        entity_type="purchase_document",
        entity_id="2026-01-04|FC|77",
        label="77",
        domain="purchases",
        route_key="purchase_document",
    )
    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")
    repository.append_turn(
        "motoshop",
        "ana",
        conversation["id"],
        "Show invoice",
        "La factura 77 fue recibida; la factura 88 fue anulada.",
        request_id="retry-1",
        tools_used=["get_detalle_compra"],
        entity_refs=[
            {**ref.model_dump(), "href": "/forged"},
            {
                "entity_type": "purchase_document",
                "entity_id": "2026-02-02|FC|88",
                "label": "88",
                "domain": "purchases",
                "href": "/forged-canceled",
            },
        ],
    )
    chat = QAChat(
        llm_client=None,
        conversation_mgr=ConversationManager(),
        tool_executor=None,
        tool_defs=[],
        tenant_id="motoshop",
        user_id="ana",
        repository=repository,
        tenant_context=context,
    )

    replay = chat.chat("Show invoice", request_id="retry-1")

    assert replay["entity_refs"][0]["href"].endswith("/documento/77?cod_clase=FC")
    assert len(replay["entity_refs"]) == 1
    chat.tenant_context = _context("motoshop", "sales")
    denied_replay = chat.chat("Show invoice", request_id="retry-1")
    assert denied_replay["entity_refs"] == []


@pytest.fixture
def supplier_profile_client(monkeypatch: pytest.MonkeyPatch):
    class ProfileRepo:
        def __init__(self) -> None:
            self.arguments: tuple | None = None
            self.result: dict | None = {
                "proveedor": {"nit": "900111111-1", "nombre": "Shared Supplier"},
                "periodo": {"fecha_inicio": "2025-09-27", "fecha_fin": "2026-09-27"},
                "compras": {
                    "total_compras": 0,
                    "num_documentos": 0,
                    "ticket_promedio": 0,
                    "primera_compra": None,
                    "ultima_compra": None,
                    "skus_distintos": 0,
                    "productos_top": [],
                },
                "ventas_estimadas": {
                    "revenue": 0,
                    "revenue_with_cost": 0,
                    "lineas_venta": 0,
                    "lineas_con_costo": 0,
                    "margen_cobertura_pct": None,
                    "margen": None,
                    "margen_pct": None,
                    "skus_vendidos": 0,
                    "skus_con_costo": 0,
                    "metodo_atribucion": {
                        "id": "latest_supplier_per_sku",
                        "descripcion": "test",
                    },
                },
                "documentos": [],
                "paginacion": {
                    "page": 1,
                    "page_size": 20,
                    "total_documentos": 0,
                    "has_more": False,
                },
            }
            self.search_arguments: tuple | None = None

        def get_compras_proveedor_perfil(
            self, nit, fecha_inicio, fecha_fin, *, page, page_size
        ):
            self.arguments = (nit, fecha_inicio, fecha_fin, page, page_size)
            return self.result

        def get_compras_buscar(self, query, fecha_inicio, fecha_fin, *, page, page_size):
            self.search_arguments = (query, fecha_inicio, fecha_fin, page, page_size)
            return {
                "query": query,
                "periodo": {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
                "documentos": [],
                "paginacion": {
                    "page": page,
                    "page_size": page_size,
                    "total_documentos": 0,
                    "has_more": False,
                },
            }

    repo = ProfileRepo()
    authorized_user = User(
        username="managed",
        hashed_password="unused",
        email="managed@test.invalid",
        role="vendedor",
        tenants_allowed=["motoshop"],
        allowed_modules=["ventas-summary"],
        source="supabase",
    )
    overrides = {
        get_current_user: lambda: authorized_user,
        get_tenant: lambda: "motoshop",
        get_purchase_profile_repo: lambda: repo,
    }
    app.dependency_overrides.update(overrides)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, repo, authorized_user
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)


def test_supplier_profile_endpoint_auth_default_range_and_pagination(
    supplier_profile_client,
) -> None:
    client, repo, _user = supplier_profile_client

    response = client.get(
        "/api/metrics/compras-proveedor-perfil?nit_proveedor=900111111-1&page=2&page_size=25"
    )

    assert response.status_code == 200
    end = date.today()
    from motoshop_api.metrics.router import _subtract_years

    assert repo.arguments == (
        "900111111-1",
        _subtract_years(end, 1).isoformat(),
        end.isoformat(),
        2,
        25,
    )
    assert (
        response.json()["ventas_estimadas"]["metodo_atribucion"]["id"]
        == "latest_supplier_per_sku"
    )


@pytest.mark.parametrize(
    "query",
    [
        "nit_proveedor=!!",
        "nit_proveedor=900111111-1&fecha_inicio=no-date",
        "nit_proveedor=900111111-1&fecha_inicio=2026-02-01&fecha_fin=2026-01-01",
        "nit_proveedor=900111111-1&fecha_inicio=2015-01-01&fecha_fin=2026-01-01",
        "nit_proveedor=900111111-1&page=0",
        "nit_proveedor=900111111-1&page=10001",
        "nit_proveedor=900111111-1&page_size=101",
    ],
)
def test_supplier_profile_rejects_invalid_nit_dates_and_pagination(
    supplier_profile_client, query: str
) -> None:
    client, _repo, _user = supplier_profile_client

    assert client.get(f"/api/metrics/compras-proveedor-perfil?{query}").status_code == 422


def test_supplier_profile_returns_not_found_and_requires_purchase_access(
    supplier_profile_client,
) -> None:
    client, repo, user = supplier_profile_client
    repo.result = None
    assert client.get(
        "/api/metrics/compras-proveedor-perfil?nit_proveedor=900111111-1"
    ).status_code == 404

    restricted = user.model_copy(update={"allowed_modules": ["analisis"]})
    app.dependency_overrides[get_current_user] = lambda: restricted
    assert client.get(
        "/api/metrics/compras-proveedor-perfil?nit_proveedor=900111111-1"
    ).status_code == 403
    assert client.get("/api/metrics/compras-buscar?q=Alpha").status_code == 403


def test_supplier_profile_requires_authentication(client: TestClient) -> None:
    assert client.get(
        "/api/metrics/compras-proveedor-perfil?nit_proveedor=900111111-1"
    ).status_code == 401


def test_supplier_profile_endpoint_has_rate_limit(supplier_profile_client) -> None:
    from motoshop_api.metrics.router import limiter

    client, _repo, _user = supplier_profile_client
    storage = limiter._storage
    if hasattr(storage, "storage") and isinstance(storage.storage, dict):
        storage.storage.clear()

    responses = [
        client.get("/api/metrics/compras-proveedor-perfil?nit_proveedor=900111111-1")
        for _ in range(31)
    ]

    assert responses[-1].status_code == 429


def test_purchase_search_endpoint_auth_date_defaults_and_validation(
    supplier_profile_client,
) -> None:
    client, repo, _user = supplier_profile_client
    response = client.get(
        "/api/metrics/compras-buscar?q=SKU-1&page=2&page_size=25"
    )
    assert response.status_code == 200
    today = date.today()
    from motoshop_api.metrics.router import _subtract_years

    assert repo.search_arguments == (
        "SKU-1", _subtract_years(today, 1).isoformat(), today.isoformat(), 2, 25
    )
    assert client.get("/api/metrics/compras-buscar?q=x").status_code == 422
    assert client.get(
        "/api/metrics/compras-buscar?q=SKU-1&fecha_inicio=2015-01-01&fecha_fin=2026-01-01"
    ).status_code == 422


def test_purchase_search_endpoint_requires_authentication(client: TestClient) -> None:
    assert client.get("/api/metrics/compras-buscar?q=SKU-1").status_code == 401


def test_purchase_search_route_is_registered_once() -> None:
    matching_routes = [
        route for route in app.routes
        if getattr(route, "path", None) == "/api/metrics/compras-buscar"
        and "GET" in getattr(route, "methods", set())
    ]

    assert len(matching_routes) == 1


def test_supplier_profile_actual_aggregates_pagination_and_estimated_methodology(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    _como_compras_reales(tenant_databases.paths["motoshop"])
    repo = DuckDBMetricsRepo(db_path=tenant_databases.paths["motoshop"], tenant="motoshop")
    first = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-01-01", "2026-04-01", page=1, page_size=2
    )
    assert first is not None
    # La NC del 2026-01-03 (200) no es una compra: no suma.
    assert first["compras"]["total_compras"] == 150
    assert first["compras"]["num_documentos"] == 3
    assert first["compras"]["ticket_promedio"] == pytest.approx(50)
    assert first["compras"]["skus_distintos"] == 3
    assert first["compras"]["productos_top"][0] == {
        "cod_producto": "SKU-3",
        "nombre": "Gamma part",
        "unidades": 5.0,
        "total_compras": 150.0,
        "documentos": 1,
    }
    assert first["compras"]["productos_top"][0]["cod_producto"] == "SKU-3"
    assert len(first["documentos"]) == 2
    assert first["paginacion"] == {
        "page": 1,
        "page_size": 2,
        "total_documentos": 3,
        "has_more": True,
    }
    assert first["documentos"][0]["business_date"] == "2026-01-05"
    assert first["documentos"][0]["cod_clase"] == "S18"
    assert first["documentos"][0]["num_documento"] == "100"

    second = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-01-01", "2026-04-01", page=2, page_size=2
    )
    assert second is not None
    assert len(second["documentos"]) == 1
    assert second["paginacion"]["has_more"] is False

    estimated = first["ventas_estimadas"]
    assert estimated["revenue"] == 150
    assert estimated["revenue_with_cost"] == 100
    assert estimated["margen_cobertura_pct"] == pytest.approx(66.67)
    assert estimated["lineas_venta"] == 2
    assert estimated["lineas_con_costo"] == 1
    assert estimated["margen"] == 80
    assert estimated["margen_pct"] == 80
    assert estimated["skus_vendidos"] == 2
    assert estimated["skus_con_costo"] == 1
    assert estimated["metodo_atribucion"]["id"] == "latest_supplier_per_sku"
    assert "compra válida más reciente" in estimated["metodo_atribucion"]["descripcion"]
    assert (
        "no representa ventas facturadas directamente"
        in estimated["metodo_atribucion"]["descripcion"]
    )


def test_supplier_profile_excludes_duplicated_document_identity_from_all_aggregates(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    db_path = tenant_databases.paths["motoshop"]
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO silver_fact_compras VALUES "
            "('2026-01-04', '77', 'FC', '900222222-2', 'Shared Supplier', 999, 'B')"
        )
    _como_compras_reales(db_path)

    repo = DuckDBMetricsRepo(db_path=db_path, tenant="motoshop")
    profile = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-01-01", "2026-04-01", page=1, page_size=20
    )

    assert profile is not None
    assert profile["compras"]["total_compras"] == 100
    assert profile["compras"]["num_documentos"] == 2
    assert profile["paginacion"]["total_documentos"] == len(profile["documentos"]) == 2
    assert all(document["num_documento"] != "77" for document in profile["documentos"])
    assert all(
        product["cod_producto"] != "SKU-3"
        for product in profile["compras"]["productos_top"]
    )


def test_supplier_profile_empty_range_and_supplier_missing_from_tenant(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    _como_compras_reales(tenant_databases.paths["motoshop"])
    repo = DuckDBMetricsRepo(db_path=tenant_databases.paths["motoshop"], tenant="motoshop")
    empty = repo.get_compras_proveedor_perfil(
        "900111111-1", "2030-01-01", "2030-12-31", page=1, page_size=20
    )

    assert empty is not None
    assert empty["compras"]["total_compras"] == 0
    assert empty["compras"]["num_documentos"] == 0
    assert empty["documentos"] == []
    assert empty["ventas_estimadas"]["revenue"] == 0
    canceled_only = repo.get_compras_proveedor_perfil(
        "900333333-3", "2026-01-01", "2026-04-01"
    )
    assert canceled_only is not None
    assert canceled_only["compras"]["num_documentos"] == 0
    assert canceled_only["documentos"] == []
    unknown_cost = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-03-03", "2026-03-03"
    )
    assert unknown_cost is not None
    assert unknown_cost["ventas_estimadas"]["revenue"] == 50
    assert unknown_cost["ventas_estimadas"]["revenue_with_cost"] == 0
    assert unknown_cost["ventas_estimadas"]["margen"] is None
    assert unknown_cost["ventas_estimadas"]["margen_pct"] is None
    assert unknown_cost["ventas_estimadas"]["lineas_venta"] == 1
    assert unknown_cost["ventas_estimadas"]["lineas_con_costo"] == 0
    assert unknown_cost["ventas_estimadas"]["skus_vendidos"] == 1
    assert unknown_cost["ventas_estimadas"]["skus_con_costo"] == 0
    assert unknown_cost["ventas_estimadas"]["margen_cobertura_pct"] == 0
    assert repo.get_compras_proveedor_perfil(
        "999999999-9", "2026-01-01", "2026-04-01"
    ) is None


@pytest.mark.parametrize(
    ("query", "expected_numbers", "expected_match_type"),
    [
        ("55", {"55"}, "factura"),
        ("900111111-1", {"55", "77", "100"}, "proveedor"),
        ("SKU-3", {"77"}, "producto"),
        ("Gamma part", {"77"}, "producto"),
    ],
)
def test_purchase_search_matches_invoice_supplier_and_products(
    tenant_databases: TenantDatabases,
    query: str,
    expected_numbers: set[str],
    expected_match_type: str,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    _como_compras_reales(tenant_databases.paths["motoshop"])
    repo = DuckDBMetricsRepo(db_path=tenant_databases.paths["motoshop"], tenant="motoshop")
    result = repo.get_compras_buscar(
        query, "2026-01-01", "2026-04-01", page=1, page_size=20
    )

    assert {doc["num_documento"] for doc in result["documentos"]} == expected_numbers
    assert all(doc["tipo_coincidencia"] == expected_match_type for doc in result["documentos"])
    if query == "Gamma part":
        assert result["documentos"][0]["productos_coincidentes"] == "Gamma part"


def test_purchase_search_keeps_duplicate_numbers_by_exact_identity_and_paginates(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    _como_compras_reales(tenant_databases.paths["motoshop"])
    repo = DuckDBMetricsRepo(db_path=tenant_databases.paths["motoshop"], tenant="motoshop")
    first = repo.get_compras_buscar("55", "2026-01-01", "2026-04-01", page=1, page_size=1)
    second = repo.get_compras_buscar("55", "2026-01-01", "2026-04-01", page=2, page_size=1)

    assert first["paginacion"] == {
        "page": 1, "page_size": 1, "total_documentos": 2, "has_more": True,
    }
    assert second["paginacion"]["has_more"] is False
    identities = {
        (document["business_date"], document["cod_clase"], document["num_documento"])
        for document in [*first["documentos"], *second["documentos"]]
    }
    # El mismo número en dos fechas son dos compras; las NC con número 55
    # no son compras y no aparecen.
    assert identities == {
        ("2026-01-02", "S18", "55"),
        ("2026-02-01", "S18", "55"),
    }
    assert "2026-02-02" not in {date for date, _, _ in identities}


def test_purchase_search_treats_like_wildcards_as_literal_and_validates_direct_input(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    _como_compras_reales(tenant_databases.paths["motoshop"])
    repo = DuckDBMetricsRepo(db_path=tenant_databases.paths["motoshop"], tenant="motoshop")
    result = repo.get_compras_buscar("%%", "2026-01-01", "2026-04-01")
    assert result["documentos"] == []
    assert result["paginacion"]["total_documentos"] == 0
    with pytest.raises(ValueError):
        repo.get_compras_buscar(" ", "2026-01-01", "2026-04-01")


def test_zero_revenue_line_with_known_cost_keeps_margin_available(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    db_path = tenant_databases.paths["motoshop"]
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO silver_fact_compras VALUES "
            "('2026-01-06', '102', 'FC', '900111111-1', 'Shared Supplier', 0, 'B')"
        )
        connection.execute(
            "INSERT INTO silver_fact_compras_detalle VALUES "
            "('SKU-5', '2026-01-06', 1, 10, 0, '102', 'FC', 'Zero-value part', 10)"
        )
        connection.execute(
            "INSERT INTO silver_fact_ventas VALUES ('2026-03-04', 'V-ZERO', 'FV', 'B')"
        )
        connection.execute(
            "INSERT INTO silver_fact_ventas_detalle VALUES "
            "('SKU-5', '2026-03-04', 0, 0, 10, 'V-ZERO', 'FV')"
        )
    _como_compras_reales(db_path)

    repo = DuckDBMetricsRepo(db_path=db_path, tenant="motoshop")
    profile = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-03-04", "2026-03-04"
    )

    assert profile is not None
    estimates = profile["ventas_estimadas"]
    assert estimates["revenue"] == 0
    assert estimates["revenue_with_cost"] == 0
    assert estimates["lineas_venta"] == estimates["lineas_con_costo"] == 1
    assert estimates["skus_vendidos"] == estimates["skus_con_costo"] == 1
    assert estimates["margen"] == 0
    assert estimates["margen_pct"] is None


def test_supplier_estimates_exclude_duplicate_sales_headers(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo

    db_path = tenant_databases.paths["motoshop"]
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO silver_fact_ventas VALUES ('2026-03-01', 'V-1', 'FV', 'B')"
        )
    _como_compras_reales(db_path)

    repo = DuckDBMetricsRepo(db_path=db_path, tenant="motoshop")
    profile = repo.get_compras_proveedor_perfil(
        "900111111-1", "2026-03-01", "2026-03-03"
    )

    assert profile is not None
    assert profile["ventas_estimadas"]["revenue"] == 50
    assert profile["ventas_estimadas"]["skus_vendidos"] == 1


def test_history_revalidates_stored_purchase_reference_without_mutating_text(
    tenant_databases: TenantDatabases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motoshop_api.llm.conversations import repository as repository_module

    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "managed")
    repository.append_turn(
        "motoshop",
        "managed",
        conversation["id"],
        "Show the invoice",
        "La factura 77 fue recibida; la factura 88 fue anulada.",
        tools_used=["get_detalle_compra"],
        entity_refs=[
            {
                "entity_type": "purchase_document",
                "entity_id": "2026-01-04|FC|77",
                "label": "old label",
                "domain": "purchases",
                "href": "/forged",
            },
            {
                "entity_type": "purchase_document",
                "entity_id": "2026-02-02|FC|88",
                "label": "88",
                "domain": "purchases",
                "href": "/forged-canceled",
            },
        ],
    )
    monkeypatch.setattr(repository_module, "get_conversation_repository", lambda: repository)
    context = _context("motoshop", "purchases")
    user = User(
        username="managed",
        hashed_password="unused",
        email="managed@test.invalid",
        role="vendedor",
        tenants_allowed=["motoshop"],
        allowed_modules=["chat-ia", "ventas-summary"],
        source="supabase",
    )
    overrides = {
        get_current_user: lambda: user,
        get_tenant: lambda: "motoshop",
        get_tenant_context: lambda: context,
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app) as client:
            response = client.get(
                f"/api/llm/chat/conversations/{conversation['id']}/messages"
            )
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)

    assert response.status_code == 200
    assistant_message = response.json()[1]
    assert assistant_message["content"] == "La factura 77 fue recibida; la factura 88 fue anulada."
    assert len(assistant_message["entity_refs"]) == 1
    assert assistant_message["entity_refs"][0]["href"].endswith("/documento/77?cod_clase=FC")


def test_history_backfills_explicit_purchase_and_supplier_mentions_read_only(
    tenant_databases: TenantDatabases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motoshop_api.llm.conversations import repository as repository_module

    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "managed")
    answer = (
        "La compra fue realizada el 2 de enero de 2026.\n"
        "Documento: 55 · Clase: FC.\n"
        "Proveedor: Shared Supplier (NIT: 900111111-1)."
    )
    repository.append_turn(
        "motoshop",
        "managed",
        conversation["id"],
        "¿Cuál fue la última compra?",
        answer,
        tools_used=["get_ultima_compra"],
        entity_refs=[],
    )
    monkeypatch.setattr(repository_module, "get_conversation_repository", lambda: repository)
    context = _context("motoshop", "purchases")
    user = User(
        username="managed",
        hashed_password="unused",
        email="managed@test.invalid",
        role="vendedor",
        tenants_allowed=["motoshop"],
        allowed_modules=["chat-ia", "ventas-summary"],
        source="supabase",
    )
    overrides = {
        get_current_user: lambda: user,
        get_tenant: lambda: "motoshop",
        get_tenant_context: lambda: context,
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app) as client:
            response = client.get(
                f"/api/llm/chat/conversations/{conversation['id']}/messages"
            )
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)

    assert response.status_code == 200
    assistant_message = response.json()[1]
    refs = assistant_message["entity_refs"]
    assert {ref["entity_type"] for ref in refs} == {"purchase_document", "supplier"}
    assert next(ref for ref in refs if ref["entity_type"] == "purchase_document")["href"] == (
        "/dashboards/compras/dia/2026-01-02/documento/55?cod_clase=FC"
    )
    supplier_ref = next(ref for ref in refs if ref["entity_type"] == "supplier")
    assert supplier_ref["href"] == "/dashboards/proveedores/900111111-1"
    assert supplier_ref["label_is_unique"] is False
    stored_message = repository.list_messages("motoshop", "managed", conversation["id"])[1]
    assert stored_message["content"] == answer
    assert stored_message["entity_refs"] == []


def test_follow_up_can_reuse_a_verified_purchase_from_conversation_history(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")
    repository.append_turn(
        "motoshop",
        "ana",
        conversation["id"],
        "¿Cuál fue la última compra?",
        "La factura 77 del 4 de enero de 2026 fue de Shared Supplier (NIT 900111111-1).",
        request_id="last-purchase",
        tools_used=["get_ultima_compra"],
        entity_refs=[],
    )

    class FollowUpLLM:
        def complete_with_tools(self, *_args, **_kwargs):
            return {"text": "La factura 77 del 4 de enero de 2026 está aquí.", "tool_calls": []}

    class Executor:
        pass

    chat = QAChat(
        FollowUpLLM(),
        ConversationManager(),
        Executor(),
        [],
        tenant_id="motoshop",
        user_id="ana",
        repository=repository,
        tenant_context=_context("motoshop", "purchases"),
    )

    reply = chat.chat(
        "Pasame el link de esa compra",
        conversation["id"],
        request_id="purchase-follow-up",
    )

    assert reply["entity_refs"] == [{
        "entity_type": "purchase_document",
        "entity_id": "2026-01-04|FC|77",
        "label": "77",
        "label_is_unique": True,
        "domain": "purchases",
        "href": "/dashboards/compras/dia/2026-01-04/documento/77?cod_clase=FC",
    }]


def test_analysis_module_supplier_sales_generates_clickable_supplier_links(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")

    class AnalysisExecutor:
        def get_data_freshness(self) -> dict:
            return {
                "fecha_maxima": "2026-03-03",
                "por_tabla": {
                    "silver_fact_compras": "2026-02-04",
                    "silver_fact_ventas": "2026-03-03",
                },
            }

        def run(self, name: str, args: dict) -> dict:
            assert name == "get_analisis_modulo"
            assert args == {"sections": ["proveedores"]}
            return {
                "status": "complete",
                "respuesta_fallback": (
                    "Resumen de proveedores (2026-03-01 a 2026-03-03):\n"
                    "- Proveedores: 1 activos en el período, 2 unidades vendidas\n\n"
                    "| Proveedor | NIT | Unidades vendidas | Ventas asociadas ($ COP) | Margen ($ COP / %) | Compras ($ COP) | Ratio V/C |\n"
                    "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |\n"
                    "| Shared Supplier | NIT: 900111111-1 | 2 | $ 100 | $ 10 (10.0%) | $ 400 | 0.25 |\n"
                ),
                "sections": {
                    "proveedores": {
                        "total_proveedores": 1,
                        "proveedores": [{
                            "nit_proveedor": "900111111-1",
                            "nombre": "Shared Supplier",
                            "total_compras": 400.0,
                            "unidades_vendidas": 2.0,
                            "revenue_periodo": 100.0,
                            "margen_periodo": 10.0,
                            "margen_pct": 10.0,
                            "ratio_venta_compra": 0.25,
                        }],
                    }
                },
                "sources": [{
                    "source_id": "duckdb-analysis-purchases",
                    "domain": "purchases",
                    "kind": "duckdb",
                    "citation": "Silver purchases by supplier",
                    "cutoff_at": "2026-02-04",
                    "status": "used",
                }],
                "freshness": [{
                    "domain": "purchases",
                    "cutoff_at": "2026-02-04",
                    "status": "current",
                }],
            }

    class NoLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Should use direct tool execution")

    chat = QAChat(
        NoLLM(),
        ConversationManager(),
        AnalysisExecutor(),
        [{"function": {"name": "get_analisis_modulo"}}],
        tenant_id="motoshop",
        user_id="ana",
        repository=repository,
        tenant_context=_context("motoshop", "purchases", "analyses"),
    )

    reply = chat.chat(
        "conglomerado de ventas en cantidades y valor en precio por proveedor",
        conversation["id"],
        request_id="supplier-conglomerate-direct",
    )

    assert reply["status"] == "complete"
    assert reply["tools_used"] == ["get_analisis_modulo"]
    assert "Unidades vendidas" in reply["text"]
    assert "Shared Supplier" in reply["text"]
    assert len(reply["entity_refs"]) == 1
    supplier_ref = reply["entity_refs"][0]
    assert supplier_ref["entity_type"] == "supplier"
    assert supplier_ref["entity_id"] == "900111111-1"
    assert supplier_ref["href"] == "/dashboards/proveedores/900111111-1"


def test_replenishment_extracts_suppliers_and_products_with_parenthesized_nit(
    tenant_databases: TenantDatabases,
) -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")

    class ReplenishExecutor:
        def get_data_freshness(self) -> dict:
            return {
                "fecha_maxima": "2026-03-03",
                "por_tabla": {
                    "silver_dim_producto": "2026-03-03",
                    "silver_fact_compras": "2026-02-04",
                    "silver_fact_ventas": "2026-03-03",
                },
            }

        def run(self, name: str, args: dict) -> dict:
            assert name == "get_productos_para_reponer"
            return {
                "status": "complete",
                "respuesta_fallback": (
                    "Productos agotados:\n\n"
                    "| Proveedor (NIT) | Producto | SKU |\n"
                    "| :--- | :--- | :--- |\n"
                    "| Shared Supplier (900111111-1) | Alpha part | SKU-1 |\n"
                ),
                "productos": [{
                    "sku": "SKU-1",
                    "nombre": "Alpha part",
                    "stock_actual": 0.0,
                    "unidad": "UND",
                    "unidades_vendidas": 10.0,
                    "valor_vendido": 100.0,
                    "cantidad_referencia": 5.0,
                    "proveedor": "Shared Supplier",
                    "nit_proveedor": "900111111-1",
                }],
                "sources": [{
                    "source_id": "duckdb-replenishment",
                    "domain": "inventory",
                    "kind": "duckdb",
                    "citation": "DuckDB replenishment",
                    "cutoff_at": "2026-03-03",
                    "status": "used",
                }],
                "freshness": [{
                    "domain": "inventory",
                    "cutoff_at": "2026-03-03",
                    "status": "current",
                }],
            }

    class NoLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Should use direct tool execution")

    chat = QAChat(
        NoLLM(),
        ConversationManager(),
        ReplenishExecutor(),
        [{"function": {"name": "get_productos_para_reponer"}}],
        tenant_id="motoshop",
        user_id="ana",
        repository=repository,
        tenant_context=_context("motoshop", "purchases", "inventory"),
    )

    reply = chat.chat(
        "Quisiera saber qué productos debería comprar ahora que no tengo en stock",
        conversation["id"],
        request_id="replenish-suppliers-test",
    )

    assert reply["status"] == "complete"
    assert reply["tools_used"] == ["get_productos_para_reponer"]
    entity_types = {ref["entity_type"] for ref in reply["entity_refs"]}
    assert "supplier" in entity_types
    assert "product" in entity_types
    supplier_ref = next(ref for ref in reply["entity_refs"] if ref["entity_type"] == "supplier")
    assert supplier_ref["entity_id"] == "900111111-1"
    assert supplier_ref["href"] == "/dashboards/proveedores/900111111-1"
    product_ref = next(ref for ref in reply["entity_refs"] if ref["entity_type"] == "product")
    assert product_ref["entity_id"] == "SKU-1"
    assert product_ref["href"] == "/dashboards/productos/SKU-1"


def test_inventario_overview_extracts_supplier_and_numeric_sku_and_persists_on_reload(
    tenant_databases: TenantDatabases,
) -> None:
    import duckdb
    from motoshop_api.llm.qa_chat import (
        _entity_candidates_mentioned_in_text,
        _persisted_entity_candidates,
        _tool_entity_candidates,
    )

    tenant_databases.close()
    with duckdb.connect(str(tenant_databases.paths["motoshop"])) as con:
        con.execute(
            "INSERT INTO silver_dim_producto VALUES ('51138', 'ACEITE MOTOR SINTETICO 10W40')"
        )
        con.execute(
            "INSERT INTO silver_fact_compras VALUES "
            "('2026-02-01', '99', 'FC', '900333333-3', 'Unique Supplier', 500.0, 'B')"
        )

    tool_output = {
        "productos_para_comprar": [{
            "sku": "51138",
            "nombre": "ACEITE MOTOR SINTETICO 10W40",
            "stock": 0.0,
            "accion": "comprar_ya",
            "sugerido_comprar": 12.0,
            "rotacion_diaria": 0.5,
            "ingreso_perdido_estimado_mes": 250000.0,
            "precio_venta": 45000.0,
            "proveedor": "Unique Supplier",
            "nit_proveedor": "900333333-3",
        }],
        "productos_para_vender_rapido": [],
    }
    candidates = _tool_entity_candidates("get_inventario_overview", tool_output)
    assert ("product", "51138") in {(c["entity_type"], c["entity_id"]) for c in candidates}
    assert ("supplier", "900333333-3") in {(c["entity_type"], c["entity_id"]) for c in candidates}

    # Numeric SKU in Markdown table row where "SKU" is only in header and product name is abbreviated
    markdown_table = (
        "| # | SKU | Producto | Proveedor |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | 51138 | Aceite 10W40 | Unique Supplier |\n"
    )
    mentioned = _entity_candidates_mentioned_in_text(
        markdown_table,
        candidates,
        _context("motoshop", "purchases", "inventory"),
    )
    assert ("product", "51138") in {(c["entity_type"], c["entity_id"]) for c in mentioned}
    assert ("supplier", "900333333-3") in {(c["entity_type"], c["entity_id"]) for c in mentioned}

    # Persisted reload retains supplier ref when tool is in _PRODUCT_REFERENCE_TOOLS
    persisted = _persisted_entity_candidates({
        "tools_used": ["get_inventario_overview"],
        "entity_refs": [
            {
                "entity_type": "supplier",
                "entity_id": "900333333-3",
                "label": "Unique Supplier",
                "domain": "purchases",
                "href": "/dashboards/proveedores/900333333-3",
            },
            {
                "entity_type": "product",
                "entity_id": "51138",
                "label": "ACEITE MOTOR SINTETICO 10W40",
                "domain": "inventory",
                "href": "/dashboards/productos/51138",
            },
        ],
    })
    assert len(persisted) == 2


def test_supplier_and_product_refs_scale_past_50_without_truncation(
    tenant_databases: TenantDatabases,
) -> None:
    import duckdb
    from motoshop_api.llm.qa_chat import _product_records
    from motoshop_api.llm.registry import resolve_purchase_document_refs, resolve_supplier_refs

    tenant_databases.close()
    with duckdb.connect(str(tenant_databases.paths["motoshop"])) as con:
        for idx in range(65):
            nit = f"900555{idx:03d}-1"
            doc = f"DOC-{idx:03d}"
            con.execute(
                "INSERT INTO silver_fact_compras VALUES ('2026-02-10', ?, 'FC', ?, ?, 100.0, 'B')",
                [doc, nit, f"Proveedor {idx:03d}"],
            )

    context = _context("motoshop", "purchases", "inventory")
    nits = [f"900555{idx:03d}-1" for idx in range(65)]
    supplier_refs = resolve_supplier_refs(context, nits)
    assert len(supplier_refs) == 65

    doc_ids = [f"2026-02-10|FC|DOC-{idx:03d}" for idx in range(65)]
    doc_refs = resolve_purchase_document_refs(context, doc_ids)
    assert len(doc_refs) == 65

    large_payload = {
        "productos": [
            {"sku": f"SKU-SCALE-{idx:03d}", "nombre": f"Product Scale {idx:03d}"}
            for idx in range(250)
        ]
    }
    extracted_products = _product_records(large_payload)
    assert len(extracted_products) == 250





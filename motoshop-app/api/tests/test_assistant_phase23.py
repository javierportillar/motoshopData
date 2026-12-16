from __future__ import annotations

from datetime import date

import httpx
import pytest
import duckdb

from motoshop_api.llm.client import LLMClient, PermanentLLMError, TransientLLMError
from motoshop_api.llm.contracts import AssistantRequest
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.qa_chat import ConversationManager, QAChat


class _AnsweringLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_with_tools(self, messages, tools, *, max_tokens):
        self.calls += 1
        return {"text": "Respuesta de prueba", "tool_calls": []}


class _ToolLoopLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_with_tools(self, messages, tools, *, max_tokens):
        self.calls += 1
        return {
            "text": "",
            "tool_calls": [
                {
                    "id": str(self.calls),
                    "function": {"name": "sales", "arguments": "{}"},
                }
            ],
        }


class _Executor:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, name, args):
        self.calls += 1
        return {"sources": []}


def _chat(llm, repository=None, executor=None) -> QAChat:
    return QAChat(
        llm,
        ConversationManager(),
        executor or _Executor(),
        [],
        tenant_id="motoshop",
        user_id="ana",
        repository=repository or InMemoryConversationRepository(),
    )


def test_assistant_request_accepts_500_characters_and_rejects_501() -> None:
    accepted = AssistantRequest(message="x" * 500)

    assert len(accepted.message) == 500
    with pytest.raises(ValueError):
        AssistantRequest(message="x" * 501)
    with pytest.raises(ValueError):
        AssistantRequest(message="")


def test_chat_does_not_call_provider_after_20_turns() -> None:
    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")
    for index in range(20):
        repository.append_turn(
            "motoshop",
            "ana",
            conversation["id"],
            f"question-{index}",
            "answer",
            request_id=f"request-{index}",
        )
    llm = _AnsweringLLM()

    result = _chat(llm, repository).chat("one more", conversation["id"])

    assert result["status"] == "needs_clarification"
    assert result["turn_count"] == 20
    assert llm.calls == 0


def test_chat_allows_the_twentieth_turn() -> None:
    repository = InMemoryConversationRepository()
    conversation = repository.create_conversation("motoshop", "ana")
    for index in range(19):
        repository.append_turn(
            "motoshop",
            "ana",
            conversation["id"],
            f"question-{index}",
            "answer",
            request_id=f"request-{index}",
        )
    llm = _AnsweringLLM()

    result = _chat(llm, repository).chat("last allowed turn", conversation["id"])

    assert result["status"] == "complete"
    assert result["turn_count"] == 20
    assert llm.calls == 1


def test_chat_stops_after_five_tool_iterations() -> None:
    llm = _ToolLoopLLM()
    executor = _Executor()

    result = _chat(llm, executor=executor).chat("consultá ventas")

    assert llm.calls == 8
    # El modelo repite la misma llamada en cada iteración: el código la ejecuta
    # una sola vez y a las siguientes les responde `llamada_repetida`.
    assert executor.calls == 1
    assert result["turn_count"] == 1
    assert "respuesta concreta" in result["text"]


def test_provider_timeout_is_transient() -> None:
    client = object.__new__(LLMClient)
    client._backends = [
        {
            "name": "go",
            "base": "https://provider.test",
            "key": "secret",
            "model": "test",
            "max_tokens": 100,
        }
    ]

    class _TimeoutHTTP:
        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("timed out")

    client._http = _TimeoutHTTP()

    with pytest.raises(TransientLLMError):
        client.complete("hello")


def test_provider_rejection_is_permanent() -> None:
    client = object.__new__(LLMClient)
    client._backends = [
        {
            "name": "go",
            "base": "https://provider.test",
            "key": "secret",
            "model": "test",
            "max_tokens": 100,
        }
    ]

    class _RejectedHTTP:
        def post(self, *args, **kwargs):
            return httpx.Response(400, request=httpx.Request("POST", "https://provider.test"))

    client._http = _RejectedHTTP()

    with pytest.raises(PermanentLLMError):
        client.complete("hello")


def test_provider_retries_share_one_absolute_deadline(monkeypatch) -> None:
    import motoshop_api.llm.client as client_module

    client = object.__new__(LLMClient)
    client._backends = [
        {"name": "go", "base": "https://provider.test", "key": "secret", "model": "go", "max_tokens": 100},  # noqa: E501
        {"name": "zen", "base": "https://provider.test", "key": "secret", "model": "zen", "max_tokens": 100},  # noqa: E501
    ]
    clock = [100.0]
    timeouts = []

    class _RetryingHTTP:
        def post(self, *args, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock[0] += 20
            raise httpx.ReadTimeout("timed out")

    client._http = _RetryingHTTP()
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])

    with pytest.raises(TransientLLMError):
        client.complete("hello", deadline=130.0)

    assert timeouts == [15.0, 10.0]


def test_provider_timeout_reserves_budget_for_fallback_backend(monkeypatch) -> None:
    import motoshop_api.llm.client as client_module

    client = object.__new__(LLMClient)
    client._backends = [
        {"name": "go", "base": "https://go.test", "key": "go-key", "model": "go", "max_tokens": 100},
        {"name": "hf", "base": "https://hf.test", "key": "hf-key", "model": "hf", "max_tokens": 100},
    ]
    clock = [100.0]
    timeouts = []

    class _FallbackHTTP:
        def post(self, url, **kwargs):
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            if url.startswith("https://go.test"):
                clock[0] += timeout
                raise httpx.ReadTimeout("primary timed out")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "fallback answered"}}], "usage": {}},
                request=httpx.Request("POST", url),
            )

    client._http = _FallbackHTTP()
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])

    result = client.complete("hello", deadline=160.0)

    assert timeouts == [30.0, 30.0]
    assert result["backend"] == "hf"
    assert result["text"] == "fallback answered"


def test_tool_iterations_stop_when_the_shared_deadline_is_consumed(monkeypatch) -> None:
    import motoshop_api.llm.qa_chat as qa_module

    clock = [100.0]

    class _LoopingLLM:
        calls = 0

        def complete_with_tools(self, messages, tools, *, max_tokens, deadline):
            self.calls += 1
            clock[0] += 19
            return {
                "text": "",
                # Argumentos distintos por llamada: si fueran idénticos, el guard
                # no ejecutaría la segunda y el reloj no avanzaría igual.
                "tool_calls": [{"id": str(self.calls), "function": {"name": "sales", "arguments": f'{{"n": {self.calls}}}'}}],  # noqa: E501
            }

    class _SlowExecutor(_Executor):
        def run(self, name, args):
            result = super().run(name, args)
            clock[0] += 12
            return result

    monkeypatch.setattr(qa_module.time, "monotonic", lambda: clock[0])
    llm = _LoopingLLM()
    with pytest.raises(TransientLLMError):
        _chat(llm, executor=_SlowExecutor()).chat("consultá ventas")

    assert llm.calls == 2
    assert clock[0] == 162.0


def test_tool_result_with_date_is_serialized_before_next_llm_call() -> None:
    class _DateLLM:
        calls = 0

        def complete_with_tools(self, messages, tools, *, max_tokens, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "text": "",
                    "tool_calls": [{
                        "id": "product-1",
                        "function": {"name": "product", "arguments": "{}"},
                    }],
                }
            assert '"ultima_compra": "2026-09-13"' in messages[-1]["content"]
            return {"text": "Ficha procesada", "tool_calls": []}

    class _DateExecutor(_Executor):
        def run(self, name, args):
            return {"ultima_compra": date(2026, 9, 13)}

    result = _chat(_DateLLM(), executor=_DateExecutor()).chat("consultá el producto")

    assert result["text"] == "Ficha procesada"


def test_purchase_analysis_fallback_survives_provider_failure_after_tool_data() -> None:
    from motoshop_api.llm.client import TransientLLMError

    class _FailingAfterToolLLM:
        calls = 0

        def complete_with_tools(self, messages, tools, *, max_tokens, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "text": "",
                    "tool_calls": [{
                        "id": "audit-1",
                        "function": {
                            "name": "purchase_audit",
                            "arguments": "{}",
                        },
                    }],
                }
            raise TransientLLMError("provider unavailable after purchase data was read")

    class _AuditExecutor(_Executor):
        def run(self, name, args):
            return {
                "respuesta_fallback": "Auditoría: una compra requiere revisión.",
                "sources": [{
                    "source_id": "duckdb-purchases", "domain": "purchases",
                    "kind": "duckdb", "citation": "Purchases fixture",
                    "cutoff_at": "2026-09-13", "status": "used",
                }],
                "freshness": [{"domain": "purchases", "cutoff_at": "2026-09-13", "status": "current"}],
            }

    result = _chat(_FailingAfterToolLLM(), executor=_AuditExecutor()).chat(
        "Analiza las compras", request_id="purchase-fallback"
    )

    assert result["status"] == "partial"
    assert result["text"].startswith("Auditoría:")
    assert result["tools_used"] == ["purchase_audit"]
    assert len(result["sources"]) == 1
    assert len(result["freshness"]) == 1


def test_chat_deduplicates_repeated_purchase_evidence() -> None:
    class _RepeatedEvidenceLLM:
        calls = 0

        def complete_with_tools(self, messages, tools, *, max_tokens, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "text": "",
                    "tool_calls": [
                        {"id": str(i), "function": {"name": "sales", "arguments": "{}"}}
                        for i in range(2)
                    ],
                }
            return {"text": "Audit complete", "tool_calls": []}

    class _EvidenceExecutor(_Executor):
        def run(self, name, args):
            return {
                "sources": [{
                    "source_id": "duckdb-purchases", "domain": "purchases",
                    "kind": "duckdb", "citation": "Purchases fixture",
                    "cutoff_at": "2026-09-13", "status": "used",
                }],
                "freshness": [{"domain": "purchases", "cutoff_at": "2026-09-13", "status": "current"}],
            }

    result = _chat(_RepeatedEvidenceLLM(), executor=_EvidenceExecutor()).chat("Analiza compras")

    assert len(result["sources"]) == 1
    assert len(result["freshness"]) == 1


def test_purchase_audit_months_route_to_deterministic_tool_without_llm() -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _UnavailableLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Historical purchase audits should not need an LLM call")

    class _AuditExecutor:
        args = None

        def get_data_freshness(self):
            return {
                "fecha_maxima": "2026-09-15",
                "por_tabla": {"silver_fact_compras": "2026-09-15"},
            }

        def run(self, name, args):
            assert name == "analizar_compras_periodo"
            self.args = args
            return {
                "status": "complete",
                "respuesta_fallback": "Auditoría agosto-septiembre calculada.",
                "sources": [{
                    "source_id": "duckdb-purchases", "domain": "purchases",
                    "kind": "duckdb", "citation": "Purchases fixture",
                    "cutoff_at": "2026-09-13", "status": "used",
                }],
                "freshness": [{"domain": "purchases", "cutoff_at": "2026-09-13", "status": "current"}],
            }

    executor = _AuditExecutor()
    chat = QAChat(
        _UnavailableLLM(),
        ConversationManager(),
        executor,
        [{"function": {"name": "analizar_compras_periodo"}}],
        tenant_id="motoshop",
        user_id="ana",
        repository=InMemoryConversationRepository(),
    )
    result = chat.chat(
        "Analiza las compras de agosto y septiembre según ventas históricas y rotación",
        request_id="purchase-audit-deterministic",
    )

    assert executor.args == {"date_from": "2026-08-01", "date_to": "2026-09-30"}
    assert result["status"] == "complete"
    assert result["tools_used"] == ["analizar_compras_periodo"]
    assert result["text"] == "Auditoría agosto-septiembre calculada."


def test_explicit_planned_order_lines_route_to_deterministic_evaluator() -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _UnavailableLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Explicit product quantities should be evaluable without an LLM")

    class _PlanExecutor:
        received_items = None

        def run(self, name, args):
            assert name == "evaluar_compra_planeada"
            self.received_items = args["items"]
            return {
                "status": "complete",
                "respuesta_fallback": "La propuesta necesita ajustes según stock y rotación.",
                "sources": [],
                "freshness": [],
            }

    executor = _PlanExecutor()
    chat = QAChat(
        _UnavailableLLM(),
        ConversationManager(),
        executor,
        [{"function": {"name": "evaluar_compra_planeada"}}],
        tenant_id="motoshop",
        user_id="ana",
        repository=InMemoryConversationRepository(),
    )
    result = chat.chat(
        "Quiero pedir: 171751 x 4; KIT CAJA CADENA DR 150 DORADA CASSARELLA: 2; 3 x 12345",
        request_id="planned-order-deterministic",
    )

    assert executor.received_items == [
        {"producto": "171751", "cantidad": 4.0},
        {"producto": "KIT CAJA CADENA DR 150 DORADA CASSARELLA", "cantidad": 2.0},
        {"producto": "12345", "cantidad": 3.0},
    ]
    assert result["status"] == "complete"
    assert result["tools_used"] == ["evaluar_compra_planeada"]
    assert "ajustes" in result["text"]


def test_full_analysis_request_uses_dashboard_context_without_llm() -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _UnavailableLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Explicit full-dashboard questions use the deterministic context tool")

    class _AnalysisExecutor:
        arguments = None

        def get_data_freshness(self):
            return {"fecha_maxima": "2026-09-26"}

        def run(self, name, args):
            assert name == "get_analisis_modulo"
            self.arguments = args
            return {
                "status": "complete",
                "respuesta_fallback": "Resumen de las seis pestañas de Análisis.",
                "sources": [],
                "freshness": [],
            }

    executor = _AnalysisExecutor()
    chat = QAChat(
        _UnavailableLLM(),
        ConversationManager(),
        executor,
        [{"function": {"name": "get_analisis_modulo"}}],
        tenant_id="masvital",
        user_id="ana",
        repository=InMemoryConversationRepository(),
    )
    result = chat.chat("Explícame todo el módulo de Análisis", request_id="analysis-module-direct")

    assert executor.arguments == {}
    assert result["status"] == "complete"
    assert result["tools_used"] == ["get_analisis_modulo"]
    assert result["text"] == "Resumen de las seis pestañas de Análisis."


def test_projection_question_selects_only_projection_section_without_llm() -> None:
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _UnavailableLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("A known Analysis tab should use its deterministic data tool")

    class _AnalysisExecutor:
        arguments = None

        def run(self, name, args):
            assert name == "get_analisis_modulo"
            self.arguments = args
            return {"status": "complete", "respuesta_fallback": "Forecast explicada."}

    executor = _AnalysisExecutor()
    chat = QAChat(
        _UnavailableLLM(),
        ConversationManager(),
        executor,
        [{"function": {"name": "get_analisis_modulo"}}],
        tenant_id="masvital",
        user_id="ana",
        repository=InMemoryConversationRepository(),
    )

    result = chat.chat("Explícame la proyección mensual", request_id="analysis-projection-direct")

    assert executor.arguments == {"sections": ["proyeccion"]}
    assert result["status"] == "complete"
    assert result["tools_used"] == ["get_analisis_modulo"]
    assert result["text"] == "Forecast explicada."


def test_analysis_question_with_one_explicit_date_uses_a_single_day_range() -> None:
    from motoshop_api.llm.qa_chat import _analysis_module_request

    assert _analysis_module_request("Explica el balance del 2026-09-14") == {
        "date_from": "2026-09-14",
        "date_to": "2026-09-14",
        "sections": ["balance"],
    }


def test_supplier_analysis_uses_purchase_cutoff_not_global_latest_date() -> None:
    from motoshop_api.llm.qa_chat import _analysis_module_request

    assert _analysis_module_request(
        "Analiza proveedores de agosto",
        latest_date="2026-09-26",
        sales_cutoff="2026-09-26",
    ) is None
    assert _analysis_module_request(
        "Analiza proveedores de agosto",
        latest_date="2026-09-26",
        purchase_cutoff="2026-09-10",
        sales_cutoff="2026-09-26",
    ) == {
        "date_from": "2026-08-01",
        "date_to": "2026-08-31",
        "sections": ["proveedores"],
    }


def test_deterministic_purchase_audit_links_only_products_mentioned_in_its_answer(monkeypatch) -> None:
    from motoshop_api.llm import qa_chat
    from motoshop_api.auth.tenant_dep import TenantContext
    from motoshop_api.llm.contracts import EntityRef
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _UnavailableLLM:
        def complete_with_tools(self, *args, **kwargs):
            raise AssertionError("Deterministic purchase audits must not invoke the LLM")

    class _AuditExecutor:
        def get_data_freshness(self):
            return {
                "fecha_maxima": "2026-09-26",
                "por_tabla": {"silver_fact_compras": "2026-09-26"},
            }

        def run(self, name, args):
            assert name == "analizar_compras_periodo"
            return {
                "status": "complete",
                "respuesta_fallback": "Producto BONNAT001 SALSAS MRS TASTE: revisar stock.",
                "productos": [
                    {"codigo": "BONNAT001", "nombre": "SALSAS MRS TASTE"},
                    {"codigo": "BONNAT002", "nombre": "GALLETAS MRS TASTE"},
                ],
                "sources": [],
                "freshness": [],
            }

    def resolve_products(context, entity_ids):
        assert context.tenant_id == "masvital"
        assert entity_ids == ["BONNAT001"]
        return [EntityRef(
            entity_type="product",
            entity_id="BONNAT001",
            label="SALSAS MRS TASTE",
            domain="inventory",
            href="/dashboards/productos/BONNAT001",
        )]

    monkeypatch.setattr(qa_chat, "resolve_product_refs", resolve_products)
    chat = QAChat(
        _UnavailableLLM(),
        ConversationManager(),
        _AuditExecutor(),
        [{"function": {"name": "analizar_compras_periodo"}}],
        tenant_id="masvital",
        user_id="analyst",
        tenant_context=TenantContext(
            "masvital", "analyst", "analista", True,
            frozenset({"purchases", "sales", "inventory"}),
        ),
        repository=InMemoryConversationRepository(),
    )

    result = chat.chat(
        "Analiza las compras de agosto y septiembre según ventas históricas",
        request_id="purchase-links-deterministic",
    )

    assert [ref["entity_id"] for ref in result["entity_refs"]] == ["BONNAT001"]
    assert result["entity_refs"][0]["href"] == "/dashboards/productos/BONNAT001"


def test_llm_tool_response_attaches_refs_for_structured_product_mentions(monkeypatch) -> None:
    from motoshop_api.llm import qa_chat
    from motoshop_api.auth.tenant_dep import TenantContext
    from motoshop_api.llm.contracts import EntityRef
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat
    from motoshop_api.llm.conversations.repository import InMemoryConversationRepository

    class _ProductLLM:
        calls = 0

        def complete_with_tools(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "tool_calls": [{
                        "id": "product-detail-call",
                        "function": {
                            "name": "get_producto_detalle",
                            "arguments": '{"codigo":"BONNAT001"}',
                        },
                    }],
                }
            return {
                "text": "BONNAT001 SALSAS MRS TASTE tiene stock para revisar.",
                "tool_calls": [],
            }

    class _ProductExecutor:
        def run(self, name, args):
            assert name == "get_producto_detalle"
            return {"ficha": {"codigo": "BONNAT001", "nombre": "SALSAS MRS TASTE"}}

    def resolve_products(context, entity_ids):
        assert context.tenant_id == "motoshop"
        assert entity_ids == ["BONNAT001"]
        return [EntityRef(
            entity_type="product",
            entity_id="BONNAT001",
            label="SALSAS MRS TASTE",
            domain="inventory",
            href="/dashboards/productos/BONNAT001",
        )]

    monkeypatch.setattr(qa_chat, "resolve_product_refs", resolve_products)
    chat = QAChat(
        _ProductLLM(),
        ConversationManager(),
        _ProductExecutor(),
        [{"function": {"name": "get_producto_detalle"}}],
        tenant_id="motoshop",
        user_id="ana",
        tenant_context=TenantContext(
            "motoshop", "ana", "vendedor", True, frozenset({"inventory"})
        ),
        repository=InMemoryConversationRepository(),
    )

    result = chat.chat("Contame sobre BONNAT001", request_id="product-link-tool-call")

    assert result["text"].startswith("BONNAT001")
    assert result["entity_refs"] == [{
        "entity_type": "product",
        "entity_id": "BONNAT001",
        "label": "SALSAS MRS TASTE",
        "label_is_unique": True,
        "domain": "inventory",
        "href": "/dashboards/productos/BONNAT001",
    }]


def test_product_refs_are_not_returned_without_inventory_capability() -> None:
    from motoshop_api.auth.tenant_dep import TenantContext
    from motoshop_api.llm.qa_chat import _entity_references

    context = TenantContext("motoshop", "sales-only", "vendedor", True, frozenset({"sales"}))
    candidates = [{
        "entity_type": "product",
        "entity_id": "BONNAT001",
        "label": "SALSAS MRS TASTE",
        "domain": "inventory",
        "route_key": "product",
    }]

    assert _entity_references(candidates, "motoshop", "sales-only", context) == []
    assert _entity_references(candidates, "motoshop", "no-context") == []


def test_numeric_product_candidate_requires_canonical_name_on_same_line() -> None:
    from motoshop_api.llm.qa_chat import _entity_candidates_mentioned_in_text

    candidate = [{
        "entity_type": "product",
        "entity_id": "123456",
        "label": "Product alpha",
        "domain": "inventory",
        "route_key": "product",
    }]

    assert _entity_candidates_mentioned_in_text("Total: $123456.\nProduct alpha stock bajo.", candidate) == []
    assert _entity_candidates_mentioned_in_text(
        "Total: $123456 [nota](/dashboards/productos/Product-alpha)", candidate
    ) == []
    assert _entity_candidates_mentioned_in_text("123456 Product alpha: stock bajo.", candidate) == candidate


def test_search_products_matches_reordered_words_and_reports_ambiguity() -> None:
    from motoshop_api.llm.tools import ToolExecutor

    executor = object.__new__(ToolExecutor)
    executor._con = duckdb.connect(":memory:")
    executor._con.execute(
        """
        CREATE TABLE silver_dim_producto (
            cod_producto VARCHAR,
            nombre_producto VARCHAR,
            precio_venta_sin_iva DOUBLE,
            costo_ultima_compra DOUBLE,
            existencia DOUBLE,
            nit_proveedor VARCHAR,
            estado_producto VARCHAR,
            cod_grupo VARCHAR
        )
        """
    )
    executor._con.executemany(
        "INSERT INTO silver_dim_producto VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("171751", "KIT CAJA CADENA - DR 150 DORADA CASSARELLA", 142100, 85278, 3, "N1", "A", "G1"),
            ("175712", "KIT CAJA CADENA - DR 150 DORADA GAVIRIA", 130000, 78000, 2, "N2", "A", "G1"),
            ("SKU-OTHER", "FILTRO DE ACEITE", 10000, 5000, 4, "N3", "A", "G2"),
        ],
    )

    result = executor.search_products("cadena dr 150")

    assert result["ambiguo"] is True
    assert result["total"] == 2
    assert {item["codigo"] for item in result["productos"]} == {"171751", "175712"}


def test_purchase_analysis_tools_require_purchase_sales_and_inventory_access() -> None:
    from motoshop_api.auth.module_access import assistant_tool_allowed

    assert not assistant_tool_allowed("analizar_compras_periodo", {"purchases", "sales"})
    assert not assistant_tool_allowed("evaluar_compra_planeada", {"purchases", "inventory"})
    assert assistant_tool_allowed(
        "analizar_compras_periodo", {"purchases", "sales", "inventory"}
    )
    assert assistant_tool_allowed(
        "evaluar_compra_planeada", {"purchases", "sales", "inventory"}
    )
    assert assistant_tool_allowed("get_top_productos_periodo", {"sales"})
    assert assistant_tool_allowed("get_productos_catalogo", {"inventory"})
    assert not assistant_tool_allowed("get_productos_catalogo", {"sales"})
    assert assistant_tool_allowed("get_top_compras_periodos", {"purchases"})
    assert assistant_tool_allowed("get_compras_periodo", {"purchases"})
    assert not assistant_tool_allowed("get_productos_para_reponer", {"purchases", "sales"})
    assert assistant_tool_allowed(
        "get_productos_para_reponer", {"purchases", "sales", "inventory"}
    )


def test_analysis_context_is_available_to_analysis_or_forecast_users_without_cross_tab_leakage() -> None:
    from types import SimpleNamespace

    from motoshop_api.auth.module_access import assistant_tool_allowed
    from motoshop_api.llm.tools import ToolExecutor

    assert assistant_tool_allowed("get_analisis_modulo", {"analyses"})
    assert assistant_tool_allowed("get_analisis_modulo", {"forecasts"})
    assert not assistant_tool_allowed("get_analisis_modulo", {"sales"})

    executor = object.__new__(ToolExecutor)
    executor.tenant_context = SimpleNamespace(allowed_domains=frozenset({"forecasts"}))
    result = executor.get_analisis_modulo(sections=["balance"])

    assert result["status"] == "needs_clarification"
    assert result["sections"] == {}
    assert "proyección mensual" in result["mensaje"]


def test_purchase_analysis_tools_are_public_tool_definitions() -> None:
    from motoshop_api.llm.tools import PUBLIC_TOOL_NAMES, TOOL_DEFINITIONS
    from motoshop_api.tenants import get_tenant_config

    defined = {item["function"]["name"] for item in TOOL_DEFINITIONS}
    expected_custom_queries = {
        "get_top_productos_periodo",
        "get_top_compras_periodos",
        "get_compras_periodo",
        "get_productos_para_reponer",
    }
    assert expected_custom_queries <= PUBLIC_TOOL_NAMES
    assert expected_custom_queries <= defined
    assert {"analizar_compras_periodo", "evaluar_compra_planeada"} <= PUBLIC_TOOL_NAMES
    assert {"analizar_compras_periodo", "evaluar_compra_planeada"} <= defined
    for tenant in ("motoshop", "masvital"):
        enabled = set(get_tenant_config(tenant).agent.enabled_tools)
        assert expected_custom_queries <= enabled
        assert {"analizar_compras_periodo", "evaluar_compra_planeada"} <= enabled


def test_product_detail_resolves_a_unique_name_and_flags_missing_dashboard_metrics(monkeypatch) -> None:
    from motoshop_api.llm.tools import ToolExecutor

    product = (
        "171751", "KIT CAJA CADENA DR 150", "", "UND", 3, 85278, 85278,
        142100, 168899, "A", "G1", "N1", 0, 0, date(2026, 9, 23),
    )

    class _Result:
        def __init__(self, row=None, rows=None):
            self.row = row
            self.rows = rows or ([] if row is None else [row])

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    class _Connection:
        def execute(self, sql, params=None):
            if "FROM silver_dim_producto" in sql:
                return _Result(product if params and params[0] == "171751" else None)
            if "SELECT nombre_proveedor" in sql:
                return _Result(("INTEGRANDO SAS",))
            if "SELECT c.business_date" in sql:
                return _Result((date(2026, 9, 13), "2350", "INTEGRANDO SAS", 170556))
            if "SELECT v.business_date" in sql:
                return _Result((date(2026, 8, 25), "6943", "", 140000, 1))
            if "COUNT(*) as num_compras" in sql:
                return _Result((1, 2, 170556))
            if "COUNT(*) as num_ventas" in sql:
                return _Result((1, 1, 140000))
            if "strftime(c.business_date" in sql:
                return _Result(rows=[])
            if "SUM(valor_costo * cantidad)" in sql:
                return _Result((255834,))
            raise AssertionError(f"Unexpected query: {sql[:80]}")

    executor = object.__new__(ToolExecutor)
    executor._con = _Connection()
    executor.tenant = "motoshop"
    executor.duckdb_path = "/tmp/test-motoshop.duckdb"
    executor.search_products = lambda query, limit=8: {
        "productos": [{"codigo": "171751", "nombre": "KIT CAJA CADENA DR 150"}],
        "total": 1,
        "ambiguo": False,
    }

    class _BrokenMetricsRepo:
        def __init__(self, **kwargs):
            pass

        def get_product_detail(self, codigo, window_days):
            raise RuntimeError("dashboard fixture unavailable")

    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb.DuckDBMetricsRepo", _BrokenMetricsRepo
    )

    result = executor.get_producto_detalle("kit caja cadena dr 150")

    assert result["resolucion_busqueda"]["codigo_resuelto"] == "171751"
    assert result["ficha"]["codigo"] == "171751"
    assert result["metricas_operativas_disponibles"] is False
    assert "no se pudieron calcular" in result["metricas_operativas_mensaje"].lower()


def test_tool_errors_do_not_log_raw_arguments_or_values(caplog) -> None:
    from motoshop_api.llm.tools import ToolExecutor

    executor = object.__new__(ToolExecutor)
    executor.tenant = "motoshop"
    executor._allowed_tools = {"explode"}

    def explode(**kwargs):
        raise ValueError("provider secret should not be logged")

    executor.explode = explode
    with caplog.at_level("WARNING", logger="motoshop_api.llm.tools"):
        result = executor.run(
            "explode", {"password": "super-secret", "sku": "SKU-PRIVATE-42"}
        )

    assert result == {"error": "provider secret should not be logged"}
    assert "super-secret" not in caplog.text
    assert "SKU-PRIVATE-42" not in caplog.text
    assert "ValueError" in caplog.text


def test_tool_executor_filters_invocations_by_authenticated_domains(monkeypatch) -> None:
    from pathlib import Path

    import motoshop_api.llm.tools as tools_module
    from motoshop_api.auth.tenant_dep import TenantContext
    from motoshop_api.llm.tools import ToolExecutor

    monkeypatch.setattr(tools_module, "get_shared_connection", lambda path: object())
    monkeypatch.setattr(
        "motoshop_api.metrics.repo_duckdb._make_db_path",
        lambda tenant: Path(f"/tmp/{tenant}.duckdb"),
    )
    context = TenantContext(
        "motoshop", "sales-only", "vendedor", True, frozenset({"sales"})
    )
    executor = ToolExecutor(tenant="motoshop", user_id="sales-only", tenant_context=context)
    executor.get_kpis_today = lambda: {"authorized": True}

    assert executor.run("get_kpis_today", {}) == {"authorized": True}
    assert executor.run("get_inventory_value", {}) == {
        "error": "Tool not allowed for this tenant"
    }


def test_duplicate_request_without_conversation_reuses_persisted_response() -> None:
    repository = InMemoryConversationRepository()
    llm = _AnsweringLLM()
    chat = _chat(llm, repository)

    first = chat.chat("hola", request_id="request-once")
    duplicate = chat.chat("hola", request_id="request-once")

    assert duplicate == first
    assert llm.calls == 1
    assert len(repository.list_conversations("motoshop", "ana")) == 1


def test_sqlite_duplicate_request_without_conversation_reuses_persisted_response(tmp_path) -> None:
    from motoshop_api.llm.conversations.repository import SQLiteConversationRepository

    repository = SQLiteConversationRepository(str(tmp_path / "assistant.sqlite3"))
    llm = _AnsweringLLM()
    chat = _chat(llm, repository)

    first = chat.chat("hola", request_id="request-once")
    duplicate = chat.chat("hola", request_id="request-once")

    assert duplicate == first
    assert llm.calls == 1
    assert len(repository.list_conversations("motoshop", "ana")) == 1

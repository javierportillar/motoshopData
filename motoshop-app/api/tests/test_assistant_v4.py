"""Asistente v4: reintento del proveedor, respaldo con datos y verificación de cifras."""

from __future__ import annotations

import time

import httpx
import pytest

from motoshop_api.llm import client as client_module
from motoshop_api.llm import features as features_module
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.data_fallback import data_fallback_text, format_value

OK_BODY = {
    "choices": [{"message": {"content": "listo"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
}


def _client(monkeypatch, handler):
    monkeypatch.setattr(client_module, "RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(client_module, "_record_failure", lambda *a, **k: None)
    monkeypatch.setattr(client_module, "_record_success", lambda *a, **k: None)
    llm = client_module.LLMClient.__new__(client_module.LLMClient)
    llm._http = httpx.Client(transport=httpx.MockTransport(handler))
    llm._backends = [
        {"name": "go", "base": "http://go.test", "key": "k", "model": "m1", "max_tokens": 50},
        {"name": "zen", "base": "http://zen.test", "key": "k", "model": "m2", "max_tokens": 50},
    ]
    return llm


def _flaky(first_failure):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "zen.test":
            return httpx.Response(401, json={"error": "bad key"})
        if calls.count("go.test") == 1:
            if isinstance(first_failure, int):
                return httpx.Response(first_failure, json={"error": "x"})
            raise first_failure
        return httpx.Response(200, json=OK_BODY)

    return handler, calls


def test_features_v4_are_safe_and_in_all():
    assert {"reintento_modelo", "respaldo_datos"} <= set(features_module.SAFE_FEATURES)
    assert "reintento_modelo" in features_module.parse_features("all")
    assert features_module.ASSISTANT_VERSION.startswith("4.")


@pytest.mark.parametrize(
    "failure", [httpx.RemoteProtocolError("server disconnected"), 503, 429]
)
def test_fast_transient_failure_is_retried_once_on_same_backend(monkeypatch, failure):
    handler, calls = _flaky(failure)
    llm = _client(monkeypatch, handler)
    result = llm.complete_with_tools(
        [{"role": "user", "content": "hola"}], [], retry_transient=True
    )
    assert result["text"] == "listo" and result["backend"] == "go"
    assert result["reintentado"] is True
    assert calls == ["go.test", "go.test"]


def test_without_switch_there_is_no_retry(monkeypatch):
    handler, calls = _flaky(httpx.RemoteProtocolError("server disconnected"))
    llm = _client(monkeypatch, handler)
    with pytest.raises(client_module.TransientLLMError):
        llm.complete_with_tools([{"role": "user", "content": "hola"}], [])
    assert calls == ["go.test", "zen.test"]


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), 402])
def test_timeouts_and_account_errors_are_not_retried(monkeypatch, failure):
    handler, calls = _flaky(failure)
    llm = _client(monkeypatch, handler)
    with pytest.raises(client_module.LLMDependencyError):
        llm.complete_with_tools([{"role": "user", "content": "hola"}], [], retry_transient=True)
    assert calls == ["go.test", "zen.test"]


def test_no_retry_when_not_enough_time_left(monkeypatch):
    handler, calls = _flaky(httpx.RemoteProtocolError("server disconnected"))
    llm = _client(monkeypatch, handler)
    with pytest.raises(client_module.LLMDependencyError):
        llm.complete_with_tools(
            [{"role": "user", "content": "hola"}], [], retry_transient=True,
            deadline=time.monotonic() + 10,
        )
    assert calls == ["go.test", "zen.test"]


TOP = {
    "periodo": "2026-12",
    "productos": [
        {"codigo": "A1", "producto": "Aceite Motul 20W50", "unidades": 12, "ventas": 540000.4},
        {"codigo": "B2", "producto": "Filtro | aire", "unidades": 3, "ventas": 75000},
    ],
}


def test_format_value_uses_colombian_separators():
    assert format_value(1234567.4, "money") == "$1.234.567"
    assert format_value(12.345, "percent") == "12,3 %"
    assert format_value(1500, "integer") == "1.500"
    assert format_value(None, "money") == "—"


def test_data_fallback_shows_tool_rows_without_interpreting():
    text = data_fallback_text([("get_top_skus", {}, TOP)])
    assert text.startswith("El servicio de lenguaje no respondió")
    assert "Aceite Motul 20W50" in text and "$540.000" in text
    assert "Filtro / aire" in text  # el separador de tabla no rompe la fila
    assert data_fallback_text([("get_top_skus", {}, {"error": "x"})]) == ""
    assert data_fallback_text([]) == ""


def _chat_failing_after_tool(features):
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    class FakeLLM:
        calls = 0

        def complete_with_tools(self, messages, tools, *, max_tokens, **_kwargs):
            FakeLLM.calls += 1
            if FakeLLM.calls == 1:
                return {
                    "text": "",
                    "tool_calls": [{
                        "id": "c1",
                        "function": {"name": "get_top_skus", "arguments": "{}"},
                    }],
                    "model": "test",
                    "backend": "fake",
                }
            raise client_module.TransientLLMError("go:network_error, zen:401")

    class FakeExecutor:
        def run(self, name, args):
            return TOP

    tool_defs = [{"type": "function", "function": {
        "name": "get_top_skus", "description": "Top productos", "parameters": {"type": "object"},
    }}]
    return QAChat(FakeLLM(), ConversationManager(), FakeExecutor(), tool_defs,
                  tenant_id="motoshop", user_id="ana",
                  repository=InMemoryConversationRepository(), features=features)


def test_chat_answers_with_data_when_model_fails_after_tools():
    result = _chat_failing_after_tool("respaldo_datos").chat("¿Qué productos se vendieron más?")
    assert result["status"] == "partial"
    assert "Aceite Motul 20W50" in result["text"]


def test_chat_without_switch_keeps_v2_behavior():
    # v2: el error sube y el endpoint responde «no disponible».
    with pytest.raises(client_module.TransientLLMError):
        _chat_failing_after_tool("none").chat("¿Qué productos se vendieron más?")


def test_sales_invoices_are_not_a_purchase_listing():
    from motoshop_api.llm.purchase_queries import parse_purchase_period_request

    sales = "cómo nos fue en noviembre? cuánto vendimos, cuántas facturas y el ticket promedio"
    assert parse_purchase_period_request(sales, purchase_cutoff="2026-12-14") is None
    assert parse_purchase_period_request(
        "¿Cuáles son las compras realizadas en agosto?", purchase_cutoff="2026-12-14"
    ) is not None
    assert parse_purchase_period_request(
        "facturas de compra de noviembre y cuánto se vendió", purchase_cutoff="2026-12-14"
    ) is not None


@pytest.mark.parametrize("question", [
    "dame la lista de todos los proveedores a los que les hemos comprado este año y cuánto"
    " a cada uno",
    "necesito todos los productos con el proveedor y cuánto hay de cada uno, todos todos",
    "cuánto le compramos a cada proveedor en el último trimestre",
])
def test_module_summary_leaves_full_lists_and_other_periods_to_the_model(question):
    from motoshop_api.llm.qa_chat import _analysis_module_request

    assert _analysis_module_request(
        question, "2026-12-16", purchase_cutoff="2026-12-14", sales_cutoff="2026-12-16"
    ) is None


def test_module_summary_still_answers_its_own_questions():
    from motoshop_api.llm.qa_chat import _analysis_module_request

    assert _analysis_module_request(
        "conglomerado de ventas en cantidades y valor en precio por proveedor"
    ) == {"sections": ["proveedores"]}
    assert _analysis_module_request(
        "Analiza proveedores de agosto", "2026-09-26",
        purchase_cutoff="2026-09-10", sales_cutoff="2026-09-26",
    )["sections"] == ["proveedores"]


def test_families_offer_the_supplier_search_for_a_purchase_question():
    from motoshop_api.llm.tool_selector import select_tools
    from motoshop_api.llm.tools import TOOL_DEFINITIONS

    question = "Hice una compra a SUBLIME, dime cómo van esos productos, se han vendido?"
    plain = select_tools(question, TOOL_DEFINITIONS, tenant_id="masvital")
    family = select_tools(question, TOOL_DEFINITIONS, tenant_id="masvital", families=True)
    assert "buscar_compras_por_proveedor" not in plain.names
    assert "buscar_compras_por_proveedor" in family.names
    assert len(family.names) <= 18
    # Mismo orden que las definiciones: el prefijo sigue siendo cacheable.
    order = [d["function"]["name"] for d in TOOL_DEFINITIONS]
    assert family.names == [n for n in order if n in set(family.names)]


KPIS = [{"meses": [
    {"month": "2026-11", "ventas": 28665600, "facturas": 238},
    {"month": "2026-12", "ventas": 15110700, "facturas": 118},
]}]
KPI_ANSWER = (
    "| Ventas | $28.665.600 | $15.110.700 | -47,3% |\n| Facturas | 238 | 118 | -50,4% |\n"
    "| Ticket promedio | $120.444 | $128.057 | +6,3% |\nEn total unos $43,8 millones."
)


def test_v4_check_accepts_calculations_roundings_and_previous_answer():
    from motoshop_api.llm.grounding import check_figures_v4

    result = check_figures_v4(
        KPI_ANSWER + " Ayer fueron $623.200.", KPIS, "compara", ["Ayer vendimos $623.200"]
    )
    assert result["cifras_sin_respaldo"] >= 6  # la medida original las marca
    assert result["cifras_sin_respaldo_tras_calculo"] == 0
    assert result["cifras_derivadas"] >= 6


def test_v4_check_still_flags_invented_figures():
    from motoshop_api.llm.grounding import check_figures_v4

    result = check_figures_v4(KPI_ANSWER + " Inventado: $77.777 y 12,9%.", KPIS, "compara")
    assert result["ejemplos_tras_calculo"] == ["$77.777", "12,9%"]


def test_v4_check_does_not_let_invented_figures_back_each_other():
    from motoshop_api.llm.grounding import check_figures_v4

    # 900.000 / 300 = 3.000: coherentes entre sí, pero ninguna sale de los datos.
    answer = "Ventas $900.000, 300 facturas, ticket $3.000."
    result = check_figures_v4(answer, KPIS, "ventas")
    assert result["cifras_sin_respaldo_tras_calculo"] == 3


def _chat_with_answers(features, answers):
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    replies = iter(answers)
    seen: list[list[dict]] = []

    class FakeLLM:
        def complete_with_tools(self, messages, tools, *, max_tokens, **_kwargs):
            seen.append(messages)
            text = next(replies)
            if text == "TOOL":
                return {"text": "", "tool_calls": [{
                    "id": "c1", "function": {"name": "get_kpis_month", "arguments": "{}"},
                }], "model": "test", "backend": "fake"}
            return {"text": text, "tool_calls": [], "model": "test", "backend": "fake",
                    "tokens_input": 100, "tokens_output": 20}

    class FakeExecutor:
        def run(self, name, args):
            return KPIS[0]

    tool_defs = [{"type": "function", "function": {
        "name": "get_kpis_month", "description": "KPIs del mes", "parameters": {"type": "object"},
    }}]
    repo = InMemoryConversationRepository()
    chat = QAChat(FakeLLM(), ConversationManager(), FakeExecutor(), tool_defs,
                  tenant_id="motoshop", user_id="ana", repository=repo, features=features)
    return chat, repo, seen


def _last_trace(repo):
    rows = [m for msgs in repo._messages.values() for m in msgs if m.get("role") == "assistant"]
    return next(e for e in rows[-1].get("evidence") or [] if e.get("kind") == "agent_trace")


def test_figure_check_revises_invented_figures_once():
    invented = KPI_ANSWER + " Y el margen fue de 12,9%."
    chat, repo, seen = _chat_with_answers("verificar_cifras", ["TOOL", invented, KPI_ANSWER])
    result = chat.chat("compara noviembre con diciembre")
    assert "12,9%" not in result["text"] and "$28.665.600" in result["text"]
    trace = _last_trace(repo)
    assert trace["verificacion_cifras"]["aceptada"] is True
    check = trace["verificacion_cifras"]
    assert check["antes"] == 1 and check["despues"] == 0
    assert "12,9%" in seen[-1][-1]["content"]  # la revisión nombra la cifra


def test_figure_check_keeps_original_when_revision_is_worse_or_off():
    invented = KPI_ANSWER + " Y el margen fue de 12,9%."
    chat, repo, _ = _chat_with_answers("verificar_cifras", ["TOOL", invented, "Ok."])
    assert "12,9%" in chat.chat("compara noviembre con diciembre")["text"]
    assert _last_trace(repo)["verificacion_cifras"]["aceptada"] is False

    chat, repo, seen = _chat_with_answers("none", ["TOOL", invented])
    assert "12,9%" in chat.chat("compara noviembre con diciembre")["text"]
    trace = _last_trace(repo)
    assert "verificacion_cifras" not in trace and len(seen) == 2
    assert trace["cifras_sin_respaldo_tras_calculo"] == 1  # la medida sí queda para todos


def _sales_db(tmp_path, with_returns: bool):
    import duckdb

    db = tmp_path / ("con.duckdb" if with_returns else "sin.duckdb")
    con = duckdb.connect(str(db))
    con.execute("""
        CREATE TABLE silver_fact_ventas AS SELECT * FROM (VALUES
            (DATE '2026-11-03', '100', 'S15', 'B', 1000.0),
            (DATE '2026-11-03', '101', 'S15', 'A', 5000.0),   -- anulada
            (DATE '2026-11-04', '102', 'S16', 'B', 700.0),    -- nota S16
            (DATE '2026-11-05', '103', 'S15', 'B', 400.0),
            (DATE '2026-11-05', '103', 'S15', 'B', 400.0),    -- duplicada
            (DATE '2026-11-06', '104', 'S15', 'B', 600.0)
        ) t(business_date, num_documento, cod_clase, estado_documento, total_factura)
    """)
    if with_returns:
        con.execute("""
            CREATE TABLE silver_fact_ventas_devoluciones AS SELECT * FROM (VALUES
                ('100', 'S15', '9', 'S16', 'NC', 250.0)
            ) t(num_documento, cod_clase, nota_num_documento, nota_cod_clase, nota_prefijo,
                total_nota)
        """)
    con.close()
    return db


@pytest.mark.parametrize("with_returns, expected", [(True, 1350.0), (False, 1600.0)])
def test_month_kpis_use_the_dashboard_sales_base(tmp_path, with_returns, expected):
    from motoshop_api.llm.tools import ToolExecutor

    db = _sales_db(tmp_path, with_returns)
    kpis = ToolExecutor(tenant="motoshop", duckdb_path=str(db)).get_kpis_month("2026-11")
    # Válidas: 100 y 104 (sin anulada, sin S16, sin la duplicada); devolución restada.
    assert kpis["ventas"] == expected
    assert kpis["facturas"] == 2
    assert kpis["ticket_promedio"] == round(expected / 2, 2)

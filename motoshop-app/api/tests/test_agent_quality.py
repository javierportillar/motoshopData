"""Calidad del agente sin costo de modelo.

Fija en CI lo que el segundo análisis del RAG pidió pasar de prosa a código:
prompt coherente con las tools, presupuestos de texto, límites del loop,
contrato de errores, traza por respuesta, chequeo de cifras, diagnóstico del
proveedor y el conjunto dorado del router (evals/golden_v0.yaml).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import duckdb
import pytest

from motoshop_api import tenants
from motoshop_api.llm import client as client_module
from motoshop_api.llm.agent_guards import (
    ERROR_KINDS,
    MAX_TOOL_RESULT_CHARS,
    ToolCallGuard,
    classify_tool_error,
    shrink_for_model,
)
from motoshop_api.llm.client import (
    PermanentLLMError,
    TransientLLMError,
    provider_failure_code,
    provider_health,
)
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.grounding import check_figures
from motoshop_api.llm.qa_chat import ConversationManager, QAChat, build_qa_system
from motoshop_api.llm.retrieval import rrf_merge
from motoshop_api.llm.tools import TOOL_DEFINITIONS, ToolExecutor

API_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_DIR / "evals"))

import harness  # noqa: E402

ALL_TOOLS = {item["function"]["name"] for item in TOOL_DEFINITIONS} | {"search_business_knowledge"}
TENANTS = ("masvital", "motoshop")
# Presupuestos: techos que solo bajan. Para subirlos hay que escribir el motivo.
MAX_TOOL_DESCRIPTION_CHARS = 600
MAX_SYSTEM_PROMPT_CHARS = 16_500


@pytest.fixture(autouse=True)
def _tenants():
    tenants.load_tenants(API_DIR / "tenants.yaml")


def _named(text: str) -> set[str]:
    return {name for name in ALL_TOOLS if re.search(rf"\b{re.escape(name)}\b", text)}


def _enabled(tenant: str) -> set[str]:
    return set(tenants.get_tenant_config(tenant).agent.enabled_tools)


# ── Prompt ↔ tools ────────────────────────────────────────────────────────


@pytest.mark.parametrize("tenant", TENANTS)
def test_prompt_only_names_enabled_tools(tenant):
    prompt = build_qa_system(
        tenant, "2026-12-15", purchase_cutoff="2026-12-15", sales_cutoff="2026-12-15"
    )
    assert _named(prompt) <= _enabled(tenant), _named(prompt) - _enabled(tenant)


def test_prompt_drops_rules_for_tools_the_user_cannot_use():
    available = {"get_kpis_today", "get_kpis_month", "get_top_productos_periodo", "search_products"}
    prompt = build_qa_system("motoshop", available_tools=available)
    assert _named(prompt) <= available
    assert "Caja y Pagos" not in prompt
    assert "Ventas: KPIs" in prompt


@pytest.mark.parametrize("tenant", TENANTS)
def test_tool_descriptions_only_name_tools_of_the_same_tenant(tenant):
    enabled = _enabled(tenant)
    for item in TOOL_DEFINITIONS:
        function = item["function"]
        if function["name"] not in enabled:
            continue
        others = _named(json.dumps(function, ensure_ascii=False)) - {function["name"]}
        assert others <= enabled, (function["name"], others - enabled)


def test_masvital_has_the_batch_product_tool_and_no_empty_knowledge_tool():
    assert "get_productos_comportamiento" in _enabled("masvital")
    for tenant in TENANTS:
        assert "search_business_knowledge" not in _enabled(tenant)


# ── Presupuestos de texto ─────────────────────────────────────────────────


def test_tool_descriptions_fit_the_budget():
    long = {
        item["function"]["name"]: len(item["function"].get("description", ""))
        for item in TOOL_DEFINITIONS
        if len(item["function"].get("description", "")) > MAX_TOOL_DESCRIPTION_CHARS
    }
    assert not long


@pytest.mark.parametrize("tenant", TENANTS)
def test_system_prompt_fits_the_budget_and_keeps_dates_at_the_end(tenant):
    prompt = build_qa_system(
        tenant, "2026-12-15", purchase_cutoff="2026-12-14", sales_cutoff="2026-12-13"
    )
    assert len(prompt) <= MAX_SYSTEM_PROMPT_CHARS
    stable = prompt.split("Contexto de datos", 1)[0]
    assert not re.search(r"\b20\d{2}-\d{2}-\d{2}\b", stable)
    assert prompt.find("2026-12-14") > len(prompt) * 0.95


def test_stable_prefix_does_not_change_between_days():
    day1 = build_qa_system(
        "motoshop", "2026-12-15", purchase_cutoff="2026-12-15", sales_cutoff="2026-12-15"
    )
    day2 = build_qa_system(
        "motoshop", "2026-12-16", purchase_cutoff="2026-12-16", sales_cutoff="2026-12-16"
    )
    assert day1.split("Contexto de datos")[0] == day2.split("Contexto de datos")[0]


# ── Contrato de errores ───────────────────────────────────────────────────


def test_every_error_kind_has_a_hint():
    assert all(spec["hint"].strip() for spec in ERROR_KINDS.values())


@pytest.mark.parametrize(
    ("result", "last_error", "kind"),
    [
        ({"error": "Tool not allowed for this tenant"}, None, "tool_no_habilitada"),
        ({"error": "Tool 'x' not found"}, None, "tool_inexistente"),
        ({"error": "Tool execution failed"}, {"type": "ArgumentError"}, "argumento_invalido"),
        ({"error": "Tool execution failed"}, {"type": "CatalogException"}, "datos_no_listos"),
        ({"error": "Tool execution failed"}, {"type": "RuntimeError"}, "falla_interna"),
        ({"error": "Producto 'X1' no encontrado en el catálogo."}, None, "producto_no_encontrado"),
        (
            {"error": "period debe ser day, week o month"},
            {"type": "ValueError"},
            "argumento_invalido",
        ),
    ],
)
def test_tool_errors_reach_the_model_with_kind_and_hint(result, last_error, kind):
    payload = classify_tool_error(
        "get_kpis_month", result, last_error=last_error, tool_defs=TOOL_DEFINITIONS
    )
    assert payload["error_kind"] == kind
    assert payload["hint"] and isinstance(payload["retryable"], bool)


def test_argument_errors_list_the_valid_parameters():
    payload = classify_tool_error(
        "get_kpis_month",
        {"error": "Tool execution failed"},
        last_error={"type": "ArgumentError"},
        tool_defs=TOOL_DEFINITIONS,
    )
    assert "month" in payload["hint"]


def test_non_errors_are_left_alone():
    assert classify_tool_error("x", {"status": "empty"}, last_error=None, tool_defs=[]) is None


def test_executor_marks_argument_errors_without_changing_its_return(tmp_path):
    path = tmp_path / "x.duckdb"
    duckdb.connect(str(path)).close()
    executor = ToolExecutor(duckdb_path=str(path), tenant="motoshop")
    assert executor.run("get_kpis_month", {"mes": "2026-11"}) == {"error": "Tool execution failed"}
    assert executor.last_error == {"type": "ArgumentError", "tool": "get_kpis_month"}


# ── Límites del loop ──────────────────────────────────────────────────────


def test_guard_blocks_identical_calls_and_caps_product_cards():
    guard = ToolCallGuard({"get_producto_detalle", "get_productos_comportamiento"})
    assert guard.check("search_products", {"query": "hatsu"}) is None
    assert guard.check("search_products", {"query": "hatsu"})["error_kind"] == "llamada_repetida"
    for code in ("A1", "A2", "A3"):
        assert guard.check("get_producto_detalle", {"codigo": code}) is None
    capped = guard.check("get_producto_detalle", {"codigo": "A4"})
    assert capped["error_kind"] == "tope_por_tool"
    assert capped["siguiente_tool"] == "get_productos_comportamiento"
    assert capped["siguiente_args"] == {"skus": ["A1", "A2", "A3", "A4"]}


def test_cap_without_batch_tool_does_not_suggest_it():
    guard = ToolCallGuard({"get_producto_detalle"})
    for code in ("A1", "A2", "A3"):
        guard.check("get_producto_detalle", {"codigo": code})
    capped = guard.check("get_producto_detalle", {"codigo": "A4"})
    assert "siguiente_tool" not in capped


def test_long_results_are_trimmed_as_valid_json_with_the_total():
    rows = [{"sku": f"S{i}", "nombre": "PRODUCTO " * 5} for i in range(600)]
    trimmed, was_trimmed = shrink_for_model({"status": "complete", "productos": rows})
    assert was_trimmed
    assert len(json.dumps(trimmed, ensure_ascii=False)) <= MAX_TOOL_RESULT_CHARS
    note = trimmed["_recorte"]["listas"][0]
    assert note["campo"] == "productos" and note["total"] == 600
    assert note["mostrados"] == len(trimmed["productos"])


def test_short_results_are_not_touched():
    value = {"status": "complete", "productos": [{"sku": "A"}]}
    assert shrink_for_model(value) == (value, False)


class _LoopLLM:
    """Pide la misma búsqueda dos veces y después responde con cifras."""

    def __init__(self):
        self.calls = 0

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        usage = {"tokens_input": 1000, "tokens_output": 20, "backend": "go", "model": "m"}
        if self.calls <= 2:
            return {
                "text": "",
                "tool_calls": [
                    {
                        "id": f"c{self.calls}",
                        "function": {"name": "get_kpis_month", "arguments": '{"month": "2026-11"}'},
                    }
                ],
                **usage,
            }
        return {
            "text": "Noviembre: $123.456.789 en 812 facturas; 9,9 % más que octubre.",
            "tool_calls": [],
            **usage,
        }


def _chat(llm, executor, tenant="motoshop"):
    repo = InMemoryConversationRepository()
    chat = QAChat(
        llm,
        ConversationManager(),
        executor,
        harness.tenant_tool_defs(tenant),
        tenant_id=tenant,
        user_id="tester",
        repository=repo,
    )
    return chat, repo


def _trace(repo):
    row = [r for rows in repo._messages.values() for r in rows if r["role"] == "assistant"][-1]
    return row, next(item for item in row["evidence"] if item.get("kind") == "agent_trace")


def test_turn_runs_a_repeated_call_once_and_records_the_trace():
    executor = harness.RecordingExecutor(
        {
            "get_kpis_month": {
                "status": "complete",
                "ventas": 123456789.0,
                "facturas": 812,
                "sources": [],
                "freshness": [],
            }
        }
    )
    llm = _LoopLLM()
    chat, repo = _chat(llm, executor)

    reply = chat.chat("cómo van las ventas de noviembre?")

    assert len(executor.calls) == 1
    row, trace = _trace(repo)
    assert reply["answer_id"] == row["request_id"] == trace["answer_id"]
    assert trace["llamadas_repetidas"] == 1
    assert trace["llm_calls"] == 3 and trace["tokens_input_total"] == 3000
    assert trace["tools"][0]["args"] == {"month": "2026-11"}
    assert trace["tools"][1]["bloqueada"] == "llamada_repetida"
    # 123.456.789 y 812 vienen de la tool; el 9,9 % lo calculó el modelo.
    assert trace["cifras_sin_respaldo"] == 1
    assert trace["cifras_sin_respaldo_ejemplos"] == ["9,9 %"]


def test_deterministic_route_also_has_an_answer_id_and_trace():
    executor = harness.RecordingExecutor()
    chat, repo = _chat(harness._RouterProbeLLM(), executor)
    reply = chat.chat("cuadre de caja")
    row, trace = _trace(repo)
    assert reply["answer_id"] == trace["answer_id"]
    assert trace["ruta"] == "router" and trace["tools"][0]["name"] == "get_cash_closure"


def test_provider_failure_is_stored_with_its_cause():
    chat, repo = _chat(
        harness.FailingLLM(PermanentLLMError("No LLM providers are configured")),
        harness.RecordingExecutor(),
    )
    with pytest.raises(PermanentLLMError):
        chat.chat("cómo van las ventas?")
    row, trace = _trace(repo)
    assert row["error_code"] == "PermanentLLMError:sin_proveedor"
    assert trace["error_code"] == row["error_code"]


# ── Escenarios del arnés (mismo guion que la línea base) ──────────────────


def test_offline_scenarios_stay_within_the_new_limits():
    results = {item["id"]: item for item in harness.scenarios_eval()}
    assert results["fichas_en_serie"]["tool_ejecutadas"] <= 4
    assert results["fichas_en_serie"]["por_tool"].get("get_productos_comportamiento") == 1
    assert results["llamada_repetida"]["tool_ejecutadas"] == 1
    assert results["argumento_invalido"]["tool_repetidas_identicas"] == 0
    assert results["resultado_grande"]["chars_ultima_llamada"] < 60_000
    assert results["proveedor_sin_configurar"]["error_code"] == "PermanentLLMError:sin_proveedor"
    assert results["cifras_sin_respaldo"]["cifras_sin_respaldo"] == 2
    assert all(item["tiene_traza"] for item in results.values())


# ── Conjunto dorado del router ────────────────────────────────────────────


_GOLDEN = harness.load_golden()


@pytest.mark.parametrize(
    "case", _GOLDEN["router"] + _GOLDEN["router_holdout"], ids=lambda case: case["id"]
)
def test_router_golden_case(case):
    expected = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
    assert harness.route_of(case["tenant"], case["q"]) in expected


@pytest.mark.parametrize("case", _GOLDEN["export"], ids=lambda case: case["id"])
def test_file_request_golden_case(case):
    """Pedidos de archivo reales: tool fija o turno anterior, y archivo adjunto."""
    expected = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
    got = harness.export_of(case["tenant"], case["q"], case.get("prev"))
    assert got["ruta"] in expected
    if case.get("expect_file", True):
        assert got["archivo"], case["id"]


def test_every_live_case_names_enabled_tools():
    for case in _GOLDEN["live"]:
        enabled = _enabled(case["tenant"])
        assert set(case["expect_tools"]) & enabled, case["id"]


# ── Cifras ────────────────────────────────────────────────────────────────


def test_figures_accept_rounding_and_flag_invented_numbers():
    tool = [{"ventas": 123456789.0, "ticket": 152040.38, "margen": 0.384}]
    result = check_figures(
        "Vendiste $123,5 millones, ticket $152.040, margen 38,4 % y $107.820.000 en octubre.", tool
    )
    assert result["cifras"] == 4
    assert result["ejemplos"] == ["$107.820.000"]


def test_figures_ignore_dates_years_counts_and_list_numbers():
    text = "1. Corte 2026-12-15\n2. En 2025 hubo 3 productos y 12 facturas."
    assert check_figures(text, [])["cifras"] == 0


# ── Proveedor ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (PermanentLLMError("No LLM providers are configured"), "PermanentLLMError:sin_proveedor"),
        (TransientLLMError("LLM request deadline exceeded"), "TransientLLMError:plazo_agotado"),
        (
            PermanentLLMError("LLM call failed after trying 2 backends: go:401, zen:404"),
            "PermanentLLMError:go:401,zen:404",
        ),
        (
            TransientLLMError("LLM call failed after trying 2 backends: go:timeout, zen:429"),
            "TransientLLMError:go:timeout,zen:429",
        ),
    ],
)
def test_provider_failure_codes_keep_the_class_and_add_the_cause(exc, code):
    assert provider_failure_code(exc) == code


def test_provider_health_tracks_consecutive_failures(monkeypatch):
    monkeypatch.setattr(
        client_module,
        "_PROVIDER_STATE",
        {
            "ultimo_ok": None,
            "ultima_falla": None,
            "ultima_causa": None,
            "fallas_seguidas": 0,
            "fallas_permanentes_seguidas": 0,
        },
    )
    assert provider_health()["estado"] == "sin_datos"
    client_module._record_failure("go:401,zen:401", permanent=True)
    health = provider_health()
    assert health["estado"] == "degradado"
    assert health["ultima_causa_legible"] == "clave_invalida"
    for _ in range(2):
        client_module._record_failure("go:401,zen:401", permanent=True)
    assert provider_health()["estado"] == "caido"
    client_module._record_success()
    assert provider_health()["estado"] == "ok"


def test_failed_credential_reload_reuses_the_last_good_backends(monkeypatch):
    good = [{"name": "go", "base": "https://x", "key": "k", "model": "m", "max_tokens": 10}]
    monkeypatch.setattr(client_module, "_LAST_GOOD_BACKENDS", good)
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_API_KEY_FALLBACK", raising=False)
    monkeypatch.delenv("HF_API_TOKEN", raising=False)
    monkeypatch.setattr(client_module.settings, "opencode_api_key", "", raising=False)
    monkeypatch.setattr(client_module.settings, "opencode_api_key_fallback", "", raising=False)
    monkeypatch.setattr(client_module, "GO_API_KEY", "")
    monkeypatch.setattr(client_module, "ZEN_API_KEY", "")
    monkeypatch.setattr("motoshop_api.users.supabase_repo.is_configured", lambda: False)
    monkeypatch.setattr("motoshop_api.config._sync_env_to_os_environ", lambda: None)
    client = object.__new__(client_module.LLMClient)
    client._init_backends()
    assert client.configured_backends == ("go",)


def test_health_reports_the_provider_state():
    from fastapi.testclient import TestClient

    from motoshop_api.main import app

    body = TestClient(app).get("/health").json()
    assert body["llm"]["estado"] in {"sin_datos", "ok", "degradado", "caido"}
    assert "key" not in json.dumps(body["llm"]).lower()


# ── Búsqueda de documentos ────────────────────────────────────────────────


def test_rrf_merges_by_position_not_by_raw_score():
    vector = [{"id": "a", "similarity": 0.91}, {"id": "b", "similarity": 0.90}]
    lexical = [{"id": "b", "rank": 0.02}, {"id": "c", "rank": 0.01}]
    merged = rrf_merge({"vectorial": vector, "lexica": lexical}, limit=3)
    assert [item["id"] for item in merged] == ["b", "a", "c"]
    assert "score" not in merged[0]


def test_retriever_reports_empty_instead_of_ok(monkeypatch):
    from motoshop_api.llm.retrieval import HybridRetriever

    retriever = HybridRetriever()
    monkeypatch.setattr(HybridRetriever, "available", property(lambda self: True))
    monkeypatch.setattr(retriever._embedding, "embed", lambda text: None)
    monkeypatch.setattr(retriever, "_rpc", lambda name, payload: [])
    result = retriever.search("motoshop", "política de devoluciones")
    assert result["status"] == "empty"
    assert result["fuentes"] == {"vectorial": "sin_embedding", "lexica": "vacia"}


# ── Tool por lotes en MasVital ────────────────────────────────────────────


def test_batch_product_tool_works_without_alert_tables(tmp_path):
    path = tmp_path / "masvital_gold.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE gold_mart_ventas_diarias_sku (cod_producto VARCHAR, business_date DATE, "
        "valor_total DOUBLE, cantidad_total DOUBLE, num_facturas INTEGER)"
    )
    con.execute(
        "INSERT INTO gold_mart_ventas_diarias_sku VALUES ('HAT1', DATE '2026-12-10', 31800, 2, 2)"
    )
    con.execute(
        "CREATE TABLE gold_mart_inventario_actual (cod_producto VARCHAR, cantidad_actual DOUBLE)"
    )
    con.execute("INSERT INTO gold_mart_inventario_actual VALUES ('HAT1', 10)")
    con.execute(
        "CREATE TABLE silver_dim_producto (cod_producto VARCHAR, nombre_producto VARCHAR, "
        "precio_venta_sin_iva DOUBLE, costo_ultima_compra DOUBLE, existencia DOUBLE)"
    )
    con.execute("INSERT INTO silver_dim_producto VALUES ('HAT1', 'SODA HATSU', 15900, 9800, 10)")
    con.close()
    executor = ToolExecutor(duckdb_path=str(path), tenant="masvital")

    result = executor.run("get_productos_comportamiento", {"skus": ["HAT1", "NOEXISTE"]})

    assert result["productos"][0]["unidades_vendidas_periodo"] == 2
    assert result["codigos_no_encontrados"] == ["NOEXISTE"]
    assert set(result["campos_no_disponibles"]) == {"alerta_quiebre", "dias_sin_venta"}

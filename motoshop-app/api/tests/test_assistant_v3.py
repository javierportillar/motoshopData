"""Pruebas de los módulos del asistente v3 (todos detrás de interruptores)."""

from __future__ import annotations

import duckdb
import pytest

from motoshop_api.llm import features as features_module
from motoshop_api.llm.conversations.repository import (
    InMemoryConversationRepository,
    SQLiteConversationRepository,
)
from motoshop_api.llm.examples_bank import similar_examples
from motoshop_api.llm.feedback import (
    AnswerNotFound,
    feedback_for_answers,
    save_feedback,
    validate,
)
from motoshop_api.llm.followups import rewrite_followup
from motoshop_api.llm.lexical import BM25Index, rrf, stem, strip_accents, tokens
from motoshop_api.llm.planner import plan_question
from motoshop_api.llm.product_search import hybrid_rank
from motoshop_api.llm.semantic_layer import relevant_metrics
from motoshop_api.llm.sql_readonly import SQLRejected, run_readonly_sql, validate_sql


# --- búsqueda léxica -------------------------------------------------------

def test_lexical_normalizes_accents_plurals_and_stopwords():
    assert strip_accents("Pistón Bujía") == "piston bujia"
    assert stem("llantas") == stem("llanta")
    assert stem("dr150") == "dr150"  # los códigos con dígitos no se recortan
    assert "de" not in tokens("pastillas de freno")
    assert tokens("gracias, eso era todo") == []


def test_bm25_and_rrf_rank_the_relevant_document_first():
    index = BM25Index()
    for doc_id, text in {
        "a": "ventas del mes por vendedor",
        "b": "productos dormidos sin movimiento",
        "c": "compras por proveedor",
    }.items():
        index.add(doc_id, tokens(text))
    index.finalize()
    assert index.search(tokens("qué productos están dormidos"), limit=1)[0][0] == "b"
    fused = rrf([["x", "y"], ["y", "z"]])
    assert next(iter(fused)) == "y" if isinstance(fused, dict) else fused[0][0] == "y"


# --- interruptores ---------------------------------------------------------

def test_features_all_never_turns_on_sql(monkeypatch):
    monkeypatch.delenv("ASSISTANT_V3", raising=False)
    assert features_module.parse_features("all") == frozenset(features_module.SAFE_FEATURES)
    assert "sql_lectura" not in features_module.parse_features("all")
    assert "sql_lectura" in features_module.parse_features("all,sql_lectura")
    assert features_module.parse_features("none") == frozenset()
    assert features_module.parse_features("v2") == frozenset()


def test_features_override_beats_env_and_env_beats_tenant(monkeypatch):
    monkeypatch.setenv("ASSISTANT_V3", "ejemplos")
    assert features_module.resolve_features("motoshop") == frozenset({"ejemplos"})
    assert features_module.resolve_features("motoshop", override="none") == frozenset()
    monkeypatch.setenv("ASSISTANT_V3", "none")
    assert features_module.resolve_features("motoshop") == frozenset()


# --- calificaciones 👍/👎 ---------------------------------------------------

def _repo_with_answer(repo, user="ana"):
    conversation = repo.create_conversation("motoshop", user)
    repo.append_turn(
        "motoshop", user, conversation["id"], "¿cuánto vendimos?", "Vendimos 10.",
        request_id="req-1",
    )
    return repo


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_feedback_is_saved_once_per_answer_and_replaced(kind, tmp_path):
    repo = (InMemoryConversationRepository() if kind == "memory"
            else SQLiteConversationRepository(str(tmp_path / "chat.sqlite")))
    _repo_with_answer(repo)
    save_feedback(repo, "motoshop", "ana", "req-1", "down", "dato_incorrecto", "faltó marzo")
    save_feedback(repo, "motoshop", "ana", "req-1", "up")
    ratings = feedback_for_answers(repo, "motoshop", "ana", ["req-1"])
    assert ratings["req-1"]["rating"] == "up"
    assert ratings["req-1"].get("reason") is None


def test_feedback_only_for_own_answers():
    repo = _repo_with_answer(InMemoryConversationRepository())
    with pytest.raises(AnswerNotFound):
        save_feedback(repo, "motoshop", "otro", "req-1", "up")
    with pytest.raises(AnswerNotFound):
        save_feedback(repo, "masvital", "ana", "req-1", "up")


def test_feedback_validation():
    with pytest.raises(ValueError):
        validate("meh", None, None)
    with pytest.raises(ValueError):
        validate("down", "no_existe", None)
    with pytest.raises(ValueError):
        validate("down", "otro", "x" * 501)
    assert validate("up", "lenta", None) == ("up", None, None)


def test_feedback_endpoint_rates_own_answer(client, admin_token, monkeypatch):
    repo = _repo_with_answer(InMemoryConversationRepository(), user="admin")
    monkeypatch.setattr(
        "motoshop_api.llm.conversations.repository.get_conversation_repository", lambda: repo
    )
    headers = {"Authorization": f"Bearer {admin_token}", "X-Tenant": "motoshop"}
    ok = client.post("/api/llm/chat/answers/req-1/feedback", headers=headers,
                     json={"rating": "down", "reason": "incompleta"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["answer_id"] == "req-1" and ok.json()["rating"] == "down"
    missing = client.post("/api/llm/chat/answers/nope/feedback", headers=headers,
                          json={"rating": "up"})
    assert missing.status_code == 404
    invalid = client.post("/api/llm/chat/answers/req-1/feedback", headers=headers,
                          json={"rating": "regular"})
    assert invalid.status_code == 422


# --- SQL de solo lectura ---------------------------------------------------

@pytest.fixture()
def sql_db():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE silver_fact_ventas AS SELECT range AS n, 'B' AS estado FROM range(500)")
    con.execute("CREATE TABLE app_users AS SELECT 'admin' AS username")
    yield con
    con.close()


@pytest.mark.parametrize("sql", [
    "SELECT * FROM app_users",
    "SELECT * FROM silver_fact_ventas, app_users",
    "SELECT * FROM read_csv('C:/x.csv')",
    "SELECT getenv('HOME')",
    "DELETE FROM silver_fact_ventas",
    "SELECT 1; DROP TABLE silver_fact_ventas",
    "ATTACH 'x.duckdb' AS x",
    "COPY silver_fact_ventas TO 'x.csv'",
    "SELECT * FROM duckdb_settings()",
    # Auditoría: CTE con el nombre de una tabla real, SHOW dentro del FROM, generadores.
    "WITH app_users AS (SELECT 1) SELECT u.* FROM main.app_users u, silver_fact_ventas",
    "WITH app_users AS (SELECT * FROM app_users) SELECT * FROM app_users, silver_fact_ventas",
    "SELECT * FROM (WITH app_users AS (SELECT 1 AS x) SELECT * FROM app_users) t, app_users, "
    "silver_fact_ventas",
    "SELECT 1 FROM (SHOW ALL TABLES), silver_fact_ventas",
    "SELECT count(*) FROM (SELECT unnest(range(400000000)) FROM silver_fact_ventas)",
    "SELECT repeat('x', 500000000) FROM silver_fact_ventas",
    "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t) SELECT * FROM t, silver_fact_ventas",
])
def test_sql_validator_rejects_hostile_queries(sql_db, sql):
    with pytest.raises(SQLRejected):
        validate_sql(sql_db, sql)


def test_sql_runs_valid_select_with_row_cap(sql_db):
    validate_sql(sql_db, "WITH v AS (SELECT * FROM silver_fact_ventas) SELECT COUNT(*) FROM v")
    validate_sql(sql_db, "WITH a AS (SELECT * FROM silver_fact_ventas), b AS (SELECT * FROM a) "
                         "SELECT COUNT(*) FROM b")
    assert run_readonly_sql(sql_db, "SELECT n FROM silver_fact_ventas -- fin")["filas"]
    result = run_readonly_sql(sql_db, "SELECT n FROM silver_fact_ventas ORDER BY n")
    rows = result.get("filas") or result.get("rows") or []
    assert 0 < len(rows) <= 200


# --- seguimientos y planificador -------------------------------------------

HISTORY = [
    {"role": "user", "content": "¿Cuánto vendimos en noviembre?"},
    {"role": "assistant", "content": "En noviembre vendimos $10.000.000.",
     "tools_used": ["get_kpis_month"]},
]


def test_followup_rewrites_short_dependent_question():
    follow = rewrite_followup("¿y en octubre?", HISTORY)
    assert follow.is_followup
    assert "noviembre" in follow.standalone.lower() and "octubre" in follow.standalone.lower()


def test_full_question_with_time_words_is_not_a_followup():
    follow = rewrite_followup(
        "¿Cuáles fueron los productos más vendidos este mes en la tienda?", HISTORY
    )
    assert not follow.is_followup


def test_planner_detects_causal_and_compound_questions():
    assert plan_question("¿Por qué bajaron las ventas este mes?").kind == "causal"
    tools = {"ventas": "get_kpis_month", "dormidos": "get_dormidos"}

    def rank(part: str):
        return next((tool for word, tool in tools.items() if word in part.lower()), None)

    plan = plan_question("¿Cuánto llevamos en ventas este mes? y dime los productos dormidos", rank)
    assert plan.kind == "compuesta"
    assert len(plan.parts) == 2
    assert plan_question("¿Cuánto llevamos en ventas este mes?", rank).kind == "simple"


# --- diccionario, ejemplos, búsqueda de productos --------------------------

def test_metric_dictionary_matches_by_meaning_and_business():
    ids = [m["id"] for m in relevant_metrics("qué es el valor promedio de cada venta", "masvital")]
    assert "ticket_promedio" in ids
    motoshop_ids = [m["id"] for m in relevant_metrics("semáforo de lotes por vencer", "motoshop")]
    assert "semaforo_vencimientos" not in motoshop_ids
    assert relevant_metrics("hola, buenos días", "motoshop") == []


def test_examples_only_for_enabled_tools():
    found = similar_examples("productos que no se venden hace meses", "motoshop",
                             enabled_tools={"get_kpis_month"})
    assert all(example["tool"] == "get_kpis_month" for example in found)


def test_hybrid_product_search_uses_synonyms_models_and_codes():
    rows = [
        ("100", "BALINERA 6201 2RS"),
        ("101", "KIT ARRASTRE DR150 GAVIRIA"),
        ("102", "PASTILLAS FRENO BOXER 100"),
        ("6201", "TORNILLO 6201"),
    ]

    def text_of(row):
        return f"{row[0]} {row[1]}"

    def no_fuzzy(query, text):
        return 0.0

    top = lambda q: rows[hybrid_rank(q, rows, text_of=text_of, fuzzy_score=no_fuzzy)[0][0]][0]  # noqa: E731
    assert top("rodamiento 6201 2rs") == "100"
    assert top("kit arrastre dr 150") == "101"
    assert top("6201") == "6201"  # código exacto primero


# --- arreglos de la auditoría ---------------------------------------------

def test_feedback_supabase_errors_are_503_and_missing_table_is_cached(monkeypatch):
    import httpx

    from motoshop_api.llm import feedback as fb
    from motoshop_api.llm.conversations.repository import SupabaseConversationRepository

    repo = SupabaseConversationRepository.__new__(SupabaseConversationRepository)
    request = httpx.Request("GET", "https://x/rest/v1/agent_messages")

    def down(*_args, **_kwargs):
        raise httpx.ConnectError("sin red", request=request)

    repo.find_assistant_by_request_id = down
    with pytest.raises(fb.FeedbackUnavailable):
        fb.save_feedback(repo, "motoshop", "ana", "req-1", "up")

    calls = []
    missing = httpx.Response(404, text='{"code":"PGRST205"}', request=request)

    def no_table(*args, **kwargs):
        calls.append(args)
        raise httpx.HTTPStatusError("404", request=request, response=missing)

    monkeypatch.setattr(fb, "_TABLE_MISSING_UNTIL", [0.0])
    repo.find_assistant_by_request_id = lambda *a: {"conversation_id": "c1", "request_id": "req-1"}
    repo._request = no_table
    with pytest.raises(fb.FeedbackUnavailable):
        fb.save_feedback(repo, "motoshop", "ana", "req-1", "up")
    assert fb.feedback_for_answers(repo, "motoshop", "ana", ["req-1"]) == {}
    assert len(calls) == 1  # el historial no volvió a preguntar por la tabla


def test_hybrid_search_keeps_v2_order_and_stock_tiebreak():
    from motoshop_api.llm.tools import _product_match_score

    rows = [
        ("1", "ACEITE MOTUL 20W50 4T", 0),
        ("2", "ACEITE MOTUL 20W50 4T", 12),
        ("3", "LUBRICANTE SEMISINTETICO 20W50", 30),
    ]
    ranked = hybrid_rank("aceite motul 20w50", rows,
                         text_of=lambda r: f"{r[0]} {r[1]}",
                         fuzzy_score=_product_match_score, tiebreak=lambda r: r[2])
    codes = [rows[i][0] for i, _, _ in ranked]
    assert codes[:2] == ["2", "1"]  # mismo puntaje: primero el que tiene stock


def test_v3_context_failure_falls_back_to_v2(monkeypatch):
    from motoshop_api.llm import qa_chat as qa_module
    from motoshop_api.llm.qa_chat import ConversationManager, QAChat

    def boom(*_args, **_kwargs):
        raise RuntimeError("yaml roto")

    seen_tools = []

    class FakeLLM:
        def complete_with_tools(self, messages, tools, *, max_tokens, **_kwargs):
            seen_tools.append(len(tools))
            return {"text": "Respuesta real", "tool_calls": [], "model": "test", "backend": "fake"}

    class FakeExecutor:
        def run(self, name, args):
            return {}

    tool_defs = [{"type": "function", "function": {"name": f"tool_{i}", "description": "x",
                                                   "parameters": {"type": "object"}}}
                 for i in range(20)]
    monkeypatch.setattr(qa_module, "build_v3_context", boom)
    chat = QAChat(FakeLLM(), ConversationManager(), FakeExecutor(), tool_defs,
                  tenant_id="motoshop", user_id="ana",
                  repository=InMemoryConversationRepository(), features="all")
    result = chat.chat("¿Cuánto vendimos este mes?")
    assert result.get("status") != "error" and result["text"]
    assert seen_tools and seen_tools[0] == 20  # todas las tools, como v2
    # Filas inválidas en el historial no rompen la detección de seguimientos.
    assert rewrite_followup("¿y en octubre?", [None, *HISTORY, "x"]).is_followup


def test_selection_never_offers_fewer_than_minimum():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
    from harness import tenant_tool_defs

    from motoshop_api.llm.tool_selector import MIN_TOOLS, select_tools

    selection = select_tools("ficha del 04-118", tenant_tool_defs("motoshop"), tenant_id="motoshop")
    assert len(selection.names) >= MIN_TOOLS
    assert "get_producto_detalle" in selection.names

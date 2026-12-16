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

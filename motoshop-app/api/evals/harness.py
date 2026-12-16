"""Arnés de evaluación del asistente, sin costo de modelo.

Mide tres cosas con el mismo procedimiento antes y después de un cambio:

1. **Contexto fijo**: tamaño del prompt del sistema y de los esquemas de tools
   que viajan en cada llamada al modelo, por empresa, y tools que el prompt
   nombra sin tenerlas habilitadas.
2. **Router**: qué ruta toma cada pregunta real del conjunto dorado (tool
   determinista o LLM).
3. **Escenarios del loop**: un modelo con guion fijo reproduce los patrones
   vistos en producción (fichas en serie, llamadas repetidas, resultados
   grandes, argumentos inválidos, proveedor caído, cifras sin respaldo). El
   guion es idéntico antes y después; lo que cambia es cómo responde el código.

El modelo de guion obedece las pistas del contrato de errores cuando existen
(`error_kind` + `siguiente_tool`). Eso mide el mecanismo, no si deepseek
obedece: para eso está `run_live.py`.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from motoshop_api.llm.client import PermanentLLMError
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.qa_chat import ConversationManager, QAChat, build_qa_system
from motoshop_api.llm.tools import TOOL_DEFINITIONS
from motoshop_api.tenants import get_tenant_config

EVALS_DIR = Path(__file__).resolve().parent
GOLDEN_PATH = EVALS_DIR / "golden_v0.yaml"
CUTOFF = "2026-12-15"
ALL_TOOL_NAMES = {item["function"]["name"] for item in TOOL_DEFINITIONS} | {
    "search_business_knowledge"
}


def load_golden() -> dict[str, Any]:
    return yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))


def tenant_tool_defs(tenant: str) -> list[dict]:
    config = get_tenant_config(tenant)
    enabled = set(config.agent.enabled_tools) if config and config.agent.enabled_tools else None
    return [
        item for item in TOOL_DEFINITIONS
        if enabled is None or item["function"]["name"] in enabled
    ]


def _system_prompt(tenant: str) -> str:
    return build_qa_system(
        tenant, latest_date=CUTOFF, purchase_cutoff=CUTOFF, sales_cutoff=CUTOFF
    )


def _named_tools(text: str) -> set[str]:
    return {name for name in ALL_TOOL_NAMES if re.search(rf"\b{re.escape(name)}\b", text)}


# ── 1. Contexto fijo ──────────────────────────────────────────────────────


def static_metrics(tenant: str) -> dict[str, Any]:
    prompt = _system_prompt(tenant)
    defs = tenant_tool_defs(tenant)
    enabled = {item["function"]["name"] for item in defs}
    schema_chars = len(json.dumps(defs, ensure_ascii=False))
    descriptions = {
        item["function"]["name"]: len(item["function"].get("description", "")) for item in defs
    }
    return {
        "prompt_chars": len(prompt),
        "schema_chars": schema_chars,
        "tools": len(defs),
        # ~3,6 caracteres por token en español con JSON: estimación estable,
        # sirve para comparar antes y después, no para facturar.
        "tokens_fijos_estimados": round((len(prompt) + schema_chars) / 3.6),
        "tools_nombradas_no_habilitadas": sorted(_named_tools(prompt) - enabled),
        "descripciones_sobre_600": sorted(
            (name, size) for name, size in descriptions.items() if size > 600
        ),
        "descripcion_mas_larga": max(descriptions.values()) if descriptions else 0,
        "posicion_fechas": round(prompt.find(CUTOFF) / max(len(prompt), 1), 2),
    }


# ── Dobles de prueba ──────────────────────────────────────────────────────


def _freshness() -> dict:
    return {
        "fecha_maxima": CUTOFF,
        "por_tabla": {"silver_fact_compras": CUTOFF, "silver_fact_ventas": CUTOFF},
    }


class RecordingExecutor:
    """Ejecutor falso: registra llamadas y devuelve resultados del escenario."""

    def __init__(self, results: dict[str, Any] | None = None, default: Any = None) -> None:
        self.results = results or {}
        self.default = default if default is not None else {
            "status": "complete", "respuesta_fallback": "Listo.", "sources": [], "freshness": [],
        }
        self.calls: list[tuple[str, dict]] = []

    def get_data_freshness(self) -> dict:
        return _freshness()

    def run(self, name: str, args: dict) -> dict:
        self.calls.append((name, dict(args)))
        value = self.results.get(name, self.default)
        if callable(value):
            return value(args)
        return json.loads(json.dumps(value))


class _RouterProbeLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        return {"text": "respuesta del modelo", "tool_calls": [], "model": "probe"}


# Interruptores v3 de la corrida: "none" = v2. Lo fija offline_report().
EVAL_FEATURES: str = "none"


def _chat(tenant: str, llm, executor) -> tuple[QAChat, InMemoryConversationRepository]:
    repo = InMemoryConversationRepository()
    chat = QAChat(
        llm, ConversationManager(), executor, tenant_tool_defs(tenant),
        tenant_id=tenant, user_id="eval", repository=repo, features=EVAL_FEATURES,
    )
    return chat, repo


def _last_assistant_row(repo: InMemoryConversationRepository) -> dict:
    rows = [row for messages in repo._messages.values() for row in messages]
    return [row for row in rows if row.get("role") == "assistant"][-1]


# ── 2. Router ─────────────────────────────────────────────────────────────


def route_of(tenant: str, question: str) -> str:
    executor = RecordingExecutor()
    llm = _RouterProbeLLM()
    chat, _ = _chat(tenant, llm, executor)
    chat.chat(question)
    if llm.calls == 0 and executor.calls:
        return executor.calls[0][0]
    return "llm"


def router_eval(cases: list[dict]) -> dict[str, Any]:
    results = []
    for case in cases:
        expected = case["expect"]
        allowed = set(expected) if isinstance(expected, list) else {expected}
        got = route_of(case["tenant"], case["q"])
        results.append({
            "id": case["id"], "tenant": case["tenant"], "got": got,
            "expect": sorted(allowed), "ok": got in allowed,
        })
    passed = sum(1 for item in results if item["ok"])
    return {
        "casos": len(results),
        "aciertos": passed,
        "exactitud": round(passed / max(len(results), 1), 3),
        "fallos": [item for item in results if not item["ok"]],
        "detalle": results,
    }


# ── 2b. Decisiones de archivo ─────────────────────────────────────────────

# Resultado con una tabla, para que el ejecutor falso sea exportable.
_TABLE_RESULT = {
    "status": "complete",
    "respuesta_fallback": "Listo.",
    "filas": [{"codigo": "A1", "nombre": "Producto A", "cantidad": 3, "valor_total": 9000}],
    "sources": [],
    "freshness": [],
}


def export_of(tenant: str, question: str, prev: str | None = None) -> dict[str, Any]:
    """Ruta y adjunto de un pedido de archivo, con un turno previo opcional."""
    import tempfile

    from motoshop_api.reports import storage as storage_module
    from motoshop_api.reports.storage import ReportStorage

    executor = RecordingExecutor(default=_TABLE_RESULT)
    llm = _RouterProbeLLM()
    chat, _ = _chat(tenant, llm, executor)
    original = storage_module.get_report_storage
    with tempfile.TemporaryDirectory(prefix="eval-export-") as tmp:
        store = ReportStorage(base_dir=Path(tmp))
        storage_module.get_report_storage = lambda: store
        try:
            conversation_id = None
            if prev:
                conversation_id = chat.chat(prev)["conversation_id"]
                executor.calls.clear()
                llm.calls = 0
            envelope = chat.chat(question, conversation_id=conversation_id)
        finally:
            storage_module.get_report_storage = original
    route = executor.calls[-1][0] if llm.calls == 0 and executor.calls else "llm"
    return {"ruta": route, "archivo": bool(envelope.get("attachments")), "llm_calls": llm.calls}


def export_eval(cases: list[dict]) -> dict[str, Any]:
    results = []
    for case in cases:
        expected = case["expect"]
        allowed = set(expected) if isinstance(expected, list) else {expected}
        got = export_of(case["tenant"], case["q"], case.get("prev"))
        ok = got["ruta"] in allowed and (got["archivo"] or not case.get("expect_file", True))
        results.append({
            "id": case["id"], "tenant": case["tenant"], "got": got["ruta"],
            "archivo": got["archivo"], "expect": sorted(allowed), "ok": ok,
        })
    passed = sum(1 for item in results if item["ok"])
    return {
        "casos": len(results),
        "aciertos": passed,
        "exactitud": round(passed / max(len(results), 1), 3),
        "fallos": [item for item in results if not item["ok"]],
        "detalle": results,
    }


# ── 3. Escenarios del loop con modelo de guion ────────────────────────────


@dataclass
class ScriptedLLM:
    """Modelo de guion. `plan` es una lista de pasos: lista de tool calls o texto final.

    Si el último resultado de tool trae el contrato nuevo (`error_kind`), el
    modelo sigue la pista: usa `siguiente_tool` con `siguiente_args`, o pasa a
    redactar si la llamada era repetida o llegó al tope sin alternativa.
    """

    plan: list[Any]
    final_text: str = "Listo, este es el resumen."
    schema_chars: int = 0
    calls: int = 0
    chars_per_call: list[int] = field(default_factory=list)
    _step: int = 0
    _id: int = 0

    def _call(self, name: str, args: dict) -> dict:
        self._id += 1
        return {
            "id": f"c{self._id}",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        self.chars_per_call.append(
            len(json.dumps(messages, ensure_ascii=False, default=str))
            + len(json.dumps(tools, ensure_ascii=False))
        )
        usage = {"tokens_input": self.chars_per_call[-1] // 4, "tokens_output": 50}
        offered = {item.get("function", {}).get("name") for item in tools}
        last_tool = next(
            (m for m in reversed(messages) if m.get("role") == "tool"), None
        )
        if last_tool is not None and messages[-1].get("role") == "tool":
            try:
                payload = json.loads(last_tool["content"])
            except (TypeError, ValueError):
                payload = {}
            kind = payload.get("error_kind") if isinstance(payload, dict) else None
            if kind:
                suggestion = payload.get("siguiente_tool")
                if suggestion and suggestion in offered and kind != "llamada_repetida":
                    self._step = len(self.plan)  # abandona el guion: sigue la pista
                    return {"text": "", "tool_calls": [
                        self._call(suggestion, payload.get("siguiente_args") or {})
                    ], **usage}
                if kind in {"llamada_repetida", "tope_por_tool"}:
                    self._step = len(self.plan)
                    return {"text": self.final_text, "tool_calls": [], **usage}
        if not tools or self._step >= len(self.plan):
            return {"text": self.final_text, "tool_calls": [], **usage}
        step = self.plan[self._step]
        self._step += 1
        if isinstance(step, str):
            return {"text": step, "tool_calls": [], **usage}
        return {"text": "", "tool_calls": [self._call(n, a) for n, a in step], **usage}


class FailingLLM:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0
        self.chars_per_call: list[int] = []

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        raise self.exc


def _ficha(code: str) -> dict:
    # Tamaño parecido a una ficha real: métricas, historial y movimiento mensual.
    return {
        "codigo": code, "nombre": f"PRODUCTO {code}", "stock_actual": 12, "precio_venta": 15900,
        "costo": 9800, "margen_pct": 38.4, "velocidad_mensual": 4.2, "dias_de_stock": 86,
        "categoria_abc": "B", "proveedor": "SUBLIME",
        "historial_compras": [
            {"fecha": f"2026-{m:02d}-05", "documento": f"C{m}{code}", "cantidad": 6, "costo": 9800}
            for m in range(1, 12)
        ],
        "historial_ventas": [
            {"fecha": f"2026-{m:02d}-{d:02d}", "factura": f"F{m}{d}", "cantidad": 1, "valor": 15900}
            for m in range(6, 12) for d in (3, 9, 17, 24)
        ],
        "movimiento_mensual": [
            {"mes": f"2026-{m:02d}", "unidades": 4, "valor": 63600} for m in range(1, 12)
        ],
        "status": "complete", "sources": [], "freshness": [],
    }


def _comportamiento(args: dict) -> dict:
    skus = args.get("skus") or []
    return {
        "period": "month", "total": len(skus), "status": "complete",
        "productos": [
            {"codigo": sku, "nombre": f"PRODUCTO {sku}", "stock_actual": 12,
             "unidades_vendidas_periodo": 4, "valor_vendido_periodo": 63600}
            for sku in skus
        ],
    }


def _overview_rows(n: int) -> dict:
    return {
        "status": "complete", "total": n,
        "productos": [
            {"sku": f"SKU{i:04d}", "nombre": f"PRODUCTO DE PRUEBA NUMERO {i}", "stock": i % 17,
             "accion": "liquidar" if i % 3 else "comprar_ya", "capital_inmovilizado": 10000 + i,
             "ventas_90d": i % 5, "proveedor": "PROVEEDOR GENERICO SAS"}
            for i in range(n)
        ],
        "sources": [], "freshness": [],
    }


CODES = [f"HAT{i:03d}" for i in range(1, 9)]


def _scenarios() -> list[dict[str, Any]]:
    return [
        {
            "id": "fichas_en_serie",
            "descripcion": "MasVital pide 8 fichas una por una (patrón real: hasta 28 por turno)",
            "tenant": "masvital",
            "pregunta": "cómo van las ventas de las sodas hatsu?",
            "plan": [[("get_producto_detalle", {"codigo": code})] for code in CODES],
            "results": {
                "get_producto_detalle": lambda args: _ficha(str(args.get("codigo"))),
                "get_productos_comportamiento": _comportamiento,
            },
        },
        {
            "id": "llamada_repetida",
            "descripcion": "La misma búsqueda tres veces seguidas",
            "tenant": "motoshop",
            "pregunta": "¿qué producto corresponde a caja cadena?",
            "plan": [[("search_products", {"query": "caja cadena"})]] * 3,
            "results": {"search_products": {
                "status": "complete", "total": 2, "ambiguo": True,
                "productos": [{"codigo": "171751", "nombre": "KIT CAJA CADENA DR 150"},
                              {"codigo": "171752", "nombre": "KIT CAJA CADENA AKT 125"}],
            }},
        },
        {
            "id": "resultado_grande",
            "descripcion": "Una tool devuelve 400 filas y el modelo debe redactar con ellas",
            "tenant": "motoshop",
            "pregunta": "qué productos debería liquidar?",
            "plan": [[("get_inventario_overview", {"limit": 50})]],
            "results": {"get_inventario_overview": _overview_rows(400)},
        },
        {
            "id": "argumento_invalido",
            "descripcion": "El modelo manda un argumento que la tool no acepta y reintenta igual",
            "tenant": "motoshop",
            "pregunta": "cómo van las ventas de noviembre?",
            "plan": [[("get_kpis_month", {"mes": "2026-11"})]] * 3,
            "results": {"get_kpis_month": lambda args: (
                {"error": "Tool execution failed"} if "mes" in args
                else {"status": "complete", "ventas": 123456789, "facturas": 812}
            )},
            "executor_error_type": "ArgumentError",
        },
        {
            "id": "proveedor_sin_configurar",
            "descripcion": "No hay proveedor configurado (patrón del 16 de octubre: 0 ms)",
            "tenant": "masvital",
            "pregunta": "cómo van las ventas?",
            "failure": PermanentLLMError(
                "LLM call failed after trying 0 backends: no_providers_configured"
            ),
        },
        {
            "id": "cifras_sin_respaldo",
            "descripcion": "La respuesta trae una cifra que ninguna tool devolvió",
            "tenant": "motoshop",
            "pregunta": "cómo van las ventas de noviembre?",
            "plan": [[("get_kpis_month", {"month": "2026-11"})]],
            "results": {"get_kpis_month": {
                "status": "complete", "month": "2026-11", "ventas": 123456789.0,
                "facturas": 812, "ticket_promedio": 152040.38,
            }},
            "final_text": (
                "En noviembre vendiste $123.456.789 en 812 facturas, con ticket promedio de "
                "$152.040. Eso es un 14,5 % más que octubre, cuando vendiste $107.820.000."
            ),
        },
    ]


class _ErrorTypeExecutor(RecordingExecutor):
    """Simula el `last_error` que el ejecutor real expone tras una excepción."""

    def __init__(self, *args, error_type: str | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._error_type = error_type
        self.last_error: dict | None = None

    def run(self, name: str, args: dict) -> dict:
        result = super().run(name, args)
        self.last_error = (
            {"type": self._error_type, "tool": name}
            if isinstance(result, dict) and result.get("error") and self._error_type
            else None
        )
        return result


def run_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    tenant = scenario["tenant"]
    executor = _ErrorTypeExecutor(
        scenario.get("results"), error_type=scenario.get("executor_error_type")
    )
    if "failure" in scenario:
        llm: Any = FailingLLM(scenario["failure"])
    else:
        llm = ScriptedLLM(
            plan=list(scenario["plan"]),
            final_text=scenario.get("final_text", "Listo, este es el resumen."),
        )
    chat, repo = _chat(tenant, llm, executor)
    started = time.monotonic()
    error = None
    try:
        reply = chat.chat(scenario["pregunta"])
        status = reply.get("status")
    except Exception as exc:  # el proveedor caído se propaga al router HTTP
        reply = {}
        status = "unavailable"
        error = type(exc).__name__
    row = _last_assistant_row(repo)
    calls = executor.calls
    keys = [f"{name}:{json.dumps(args, sort_keys=True)}" for name, args in calls]
    trace = _trace_from_row(row)
    return {
        "id": scenario["id"],
        "llm_calls": llm.calls,
        "tool_ejecutadas": len(calls),
        "tool_repetidas_identicas": len(keys) - len(set(keys)),
        "por_tool": {name: sum(1 for n, _ in calls if n == name) for name, _ in calls},
        "chars_al_modelo_total": sum(llm.chars_per_call),
        "chars_ultima_llamada": llm.chars_per_call[-1] if llm.chars_per_call else 0,
        "status": status,
        "error_code": row.get("error_code"),
        "excepcion": error,
        "cifras_sin_respaldo": (trace or {}).get("cifras_sin_respaldo"),
        "tiene_traza": trace is not None,
        "answer_id": reply.get("answer_id"),
        "ms": int((time.monotonic() - started) * 1000),
    }


def _trace_from_row(row: dict) -> dict | None:
    for item in row.get("evidence") or []:
        if isinstance(item, dict) and item.get("kind") == "agent_trace":
            return item
    trace = row.get("trace")
    return trace if isinstance(trace, dict) else None


def scenarios_eval() -> list[dict[str, Any]]:
    return [run_scenario(item) for item in _scenarios()]


def offline_report(features: str = "none") -> dict[str, Any]:
    """Reporte offline. features="all" corre router, archivos y escenarios con v3."""
    global EVAL_FEATURES
    EVAL_FEATURES = features
    golden = load_golden()
    report = {
        "generado": time.strftime("%Y-%m-%d %H:%M:%S"),
        "interruptores": features,
        "contexto_fijo": {tenant: static_metrics(tenant) for tenant in ("masvital", "motoshop")},
        "router": router_eval(golden["router"]),
        "router_control": router_eval(golden.get("router_holdout", [])),
        "archivos": export_eval(golden.get("export", [])),
        "escenarios": scenarios_eval(),
    }
    from v3_eval import v3_report

    report["v3"] = v3_report(tenant_tool_defs)
    return report

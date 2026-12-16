"""Calificación 👍/👎 de las respuestas del asistente.

Es la única señal de calidad que viene del usuario: sin ella, las versiones
del asistente se comparan solo contra casos de prueba escritos por nosotros.
Cada calificación guarda una copia corta de la traza (versión de prompt,
tools y modelo, ruta y tools usadas) para poder agrupar por versión.

Se guarda en el mismo backend que las conversaciones:
- Supabase: tabla `agent_feedback` (infra/supabase/migrations/20261216_002_agent_feedback.sql).
  Si la migración aún no está aplicada se responde `FeedbackUnavailable` y la
  interfaz oculta los botones; el chat no se afecta.
- SQLite y memoria: tabla/diccionario local, para nodos sin Supabase y tests.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from threading import Lock
from typing import Any

import httpx

from motoshop_api.llm.conversations.repository import (
    InMemoryConversationRepository,
    SQLiteConversationRepository,
    SupabaseConversationRepository,
)

RATINGS = frozenset({"up", "down"})
REASONS = frozenset({"dato_incorrecto", "no_entendio", "incompleta", "lenta", "otro"})
MAX_COMMENT = 500

# Campos de la traza que sirven para comparar versiones; el resto (argumentos,
# tokens por llamada) se queda en agent_messages.evidence.
_TRACE_KEYS = (
    "version", "ruta", "prompt_hash", "prompt_version", "tools_version", "assistant_version",
    "features", "modelo", "tools_ofrecidas", "error_code", "cifras_sin_respaldo", "ms",
)


class FeedbackUnavailable(RuntimeError):
    """El almacenamiento de calificaciones no existe todavía (migración sin aplicar)."""


class AnswerNotFound(LookupError):
    """La respuesta no existe o no es de este usuario/negocio."""


# Mientras la migración agent_feedback no esté aplicada, el historial no
# vuelve a preguntar por la tabla durante 10 minutos.
_TABLE_MISSING_UNTIL = [0.0]
_MISSING_TTL_SECONDS = 600.0


def _mark_missing() -> None:
    _TABLE_MISSING_UNTIL[0] = time.monotonic() + _MISSING_TTL_SECONDS


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def trace_summary(message: dict[str, Any]) -> dict[str, Any]:
    """Resumen versionado de la traza guardada con la respuesta."""
    for item in _as_list(message.get("evidence")):
        if isinstance(item, dict) and item.get("kind") == "agent_trace":
            summary = {key: item[key] for key in _TRACE_KEYS if key in item}
            summary["tools"] = [
                tool.get("name") for tool in item.get("tools") or [] if isinstance(tool, dict)
            ]
            summary["model"] = message.get("model")
            return summary
    return {"model": message.get("model")}


def validate(rating: str, reason: str | None, comment: str | None) -> tuple[str, str | None, str | None]:
    rating = str(rating or "").strip().lower()
    if rating not in RATINGS:
        raise ValueError("rating debe ser 'up' o 'down'")
    reason = (str(reason).strip().lower() or None) if reason else None
    if reason is not None and reason not in REASONS:
        raise ValueError("motivo no reconocido")
    comment = (str(comment).strip() or None) if comment else None
    if comment and len(comment) > MAX_COMMENT:
        raise ValueError(f"el comentario supera {MAX_COMMENT} caracteres")
    if rating == "up":
        reason = None
    return rating, reason, comment


_sqlite_lock = Lock()


def _sqlite_init(repo: SQLiteConversationRepository) -> None:
    with _sqlite_lock, repo._connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_feedback (
                tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, answer_id TEXT NOT NULL,
                conversation_id TEXT, rating TEXT NOT NULL, reason TEXT, comment TEXT,
                trace TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, user_id, answer_id)
            )
            """
        )


def save_feedback(
    repo: Any,
    tenant_id: str,
    user_id: str,
    answer_id: str,
    rating: str,
    reason: str | None = None,
    comment: str | None = None,
) -> dict[str, Any]:
    """Guarda (o reemplaza) la calificación de una respuesta propia."""
    rating, reason, comment = validate(rating, reason, comment)
    answer_id = str(answer_id or "").strip()
    if not answer_id or len(answer_id) > 120:
        raise AnswerNotFound(answer_id)
    try:
        message = repo.find_assistant_by_request_id(tenant_id, user_id, answer_id)
    except (httpx.HTTPError, OSError) as exc:
        # Supabase caído o lento: el usuario puede reintentar; no es un 500.
        raise FeedbackUnavailable("no se pudo leer la respuesta") from exc
    if not message:
        raise AnswerNotFound(answer_id)
    now = _now()
    row = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "answer_id": answer_id,
        "conversation_id": message.get("conversation_id"),
        "rating": rating,
        "reason": reason,
        "comment": comment,
        "trace": trace_summary(message),
        "updated_at": now,
    }
    if isinstance(repo, SupabaseConversationRepository):
        try:
            repo._request(
                "POST",
                "agent_feedback",
                params={"on_conflict": "tenant_id,user_id,answer_id"},
                json=row,
                headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        except httpx.HTTPStatusError as exc:
            body = exc.response.text or ""
            if exc.response.status_code == 404 or "PGRST205" in body or "42P01" in body:
                _mark_missing()
                raise FeedbackUnavailable("agent_feedback no existe") from exc
            raise FeedbackUnavailable(f"supabase {exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise FeedbackUnavailable("supabase no respondió") from exc
        _TABLE_MISSING_UNTIL[0] = 0.0
    elif isinstance(repo, SQLiteConversationRepository):
        _sqlite_init(repo)
        with _sqlite_lock, repo._connect() as con:
            con.execute(
                """
                INSERT INTO agent_feedback (tenant_id, user_id, answer_id, conversation_id,
                    rating, reason, comment, trace, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, user_id, answer_id) DO UPDATE SET
                    rating=excluded.rating, reason=excluded.reason,
                    comment=excluded.comment, trace=excluded.trace,
                    updated_at=excluded.updated_at
                """,
                (tenant_id, user_id, answer_id, row["conversation_id"], rating, reason,
                 comment, json.dumps(row["trace"], default=str), now, now),
            )
    elif isinstance(repo, InMemoryConversationRepository):
        store = repo.__dict__.setdefault("_feedback", {})
        previous = store.get((tenant_id, user_id, answer_id), {})
        store[(tenant_id, user_id, answer_id)] = {
            **row, "created_at": previous.get("created_at", now)
        }
    else:
        raise FeedbackUnavailable(type(repo).__name__)
    return {"answer_id": answer_id, "rating": rating, "reason": reason}


def feedback_for_answers(
    repo: Any, tenant_id: str, user_id: str, answer_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Calificación vigente por answer_id. Nunca falla: sin tabla, sin datos."""
    ids = sorted({str(item) for item in answer_ids if item})
    if not ids:
        return {}
    try:
        if isinstance(repo, SupabaseConversationRepository):
            if time.monotonic() < _TABLE_MISSING_UNTIL[0]:
                return {}  # la tabla no existe: no repetir la consulta en cada historial
            quoted = ",".join(f'"{item}"' for item in ids if '"' not in item and "," not in item)
            rows = repo._request(
                "GET",
                "agent_feedback",
                params={
                    "tenant_id": f"eq.{tenant_id}",
                    "user_id": f"eq.{user_id}",
                    "answer_id": f"in.({quoted})",
                    "select": "answer_id,rating,reason",
                },
            )
        elif isinstance(repo, SQLiteConversationRepository):
            _sqlite_init(repo)
            marks = ",".join("?" for _ in ids)
            with repo._connect() as con:
                rows = [
                    dict(row)
                    for row in con.execute(
                        "SELECT answer_id, rating, reason FROM agent_feedback "
                        f"WHERE tenant_id=? AND user_id=? AND answer_id IN ({marks})",
                        (tenant_id, user_id, *ids),
                    ).fetchall()
                ]
        elif isinstance(repo, InMemoryConversationRepository):
            store = repo.__dict__.get("_feedback", {})
            rows = [
                store[(tenant_id, user_id, item)]
                for item in ids
                if (tenant_id, user_id, item) in store
            ]
        else:
            return {}
    except httpx.HTTPStatusError as exc:
        body = exc.response.text or ""
        if exc.response.status_code == 404 or "PGRST205" in body or "42P01" in body:
            _mark_missing()
        return {}
    except Exception:  # noqa: BLE001 - la calificación nunca rompe el historial
        return {}
    return {
        str(row["answer_id"]): {"rating": row.get("rating"), "reason": row.get("reason")}
        for row in rows
        if row.get("answer_id")
    }

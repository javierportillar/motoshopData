"""Recuperación híbrida tenant-scoped para conocimiento no estructurado.

Los datos transaccionales siguen viniendo de tools DuckDB. Este módulo sólo
consulta chunks documentales indexados en Supabase (pgvector + FTS).
"""

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any

import httpx

from motoshop_api.config import settings

logger = logging.getLogger(__name__)


class EmbeddingClient:
    def __init__(self) -> None:
        self.base = (
            settings.embedding_api_base or os.environ.get("EMBEDDING_API_BASE", "")
        ).rstrip("/")
        self.key = settings.embedding_api_key or os.environ.get("EMBEDDING_API_KEY", "")
        self.model = settings.embedding_model or os.environ.get(
            "EMBEDDING_MODEL", "text-embedding-3-small"
        )
        self._http = httpx.Client(timeout=httpx.Timeout(15.0))

    def embed(self, text: str) -> list[float] | None:
        if not self.base or not self.key:
            return None
        try:
            response = self._http.post(
                f"{self.base}/embeddings",
                headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
                json={"model": self.model, "input": text},
            )
            response.raise_for_status()
            data = response.json()
            vector = data.get("data", [{}])[0].get("embedding")
            return vector if isinstance(vector, list) else None
        except Exception:
            logger.warning("embedding_request_failed", exc_info=True)
            return None


class HybridRetriever:
    def __init__(self) -> None:
        self._embedding = EmbeddingClient()
        self._http = httpx.Client(timeout=httpx.Timeout(8.0))

    @property
    def available(self) -> bool:
        return bool(settings.supabase_url and settings.supabase_service_key)

    def _headers(self) -> dict[str, str]:
        key = settings.supabase_service_key
        return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _rpc(self, name: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        response = self._http.post(
            f"{settings.supabase_url.rstrip('/')}/rest/v1/rpc/{name}",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []

    def search(self, tenant_id: str, query: str, limit: int = 5) -> dict[str, Any]:
        """Búsqueda híbrida con fusión por posición (RRF, k=60).

        La similitud coseno y `ts_rank_cd` están en escalas distintas: no se
        comparan. Cada fuente aporta 1 / (k + posición) y el estado dice qué
        pasó con cada una, para que "sin documentos" no parezca "sin respuesta".
        """
        if not query.strip() or not self.available:
            return {"results": [], "sources": [], "status": "unavailable", "fuentes": {}}
        limit = max(1, min(limit, 20))
        candidates = max(limit * 4, 20)
        by_source: dict[str, list[dict[str, Any]]] = {}
        source_status: dict[str, str] = {}
        vector = self._embedding.embed(query)
        if vector is None:
            source_status["vectorial"] = "sin_embedding"
        else:
            try:
                by_source["vectorial"] = self._rpc(
                    "match_rag_chunks",
                    {"p_tenant_id": tenant_id, "p_query_embedding": vector,
                     "p_match_count": candidates},
                )
                source_status["vectorial"] = "ok" if by_source["vectorial"] else "vacia"
            except Exception:
                logger.warning("rag_vector_failed tenant=%s", tenant_id, exc_info=True)
                source_status["vectorial"] = "fallo"
        try:
            by_source["lexica"] = self._rpc(
                "search_rag_chunks",
                {"p_tenant_id": tenant_id, "p_query": query, "p_match_count": candidates},
            )
            source_status["lexica"] = "ok" if by_source["lexica"] else "vacia"
        except Exception:
            logger.warning("rag_lexical_failed tenant=%s", tenant_id, exc_info=True)
            source_status["lexica"] = "fallo"

        result = rrf_merge(by_source, limit=limit)
        if result:
            status = "ok"
        elif all(value == "fallo" for value in source_status.values()):
            status = "unavailable"
        else:
            status = "empty"
        return {
            "results": result,
            "sources": [{"source": item["source"], "section": item["section"]} for item in result],
            "status": status,
            "fuentes": source_status,
        }


RRF_K = 60


def rrf_merge(
    by_source: dict[str, list[dict[str, Any]]], *, limit: int, k: int = RRF_K
) -> list[dict[str, Any]]:
    """Reciprocal Rank Fusion: suma 1/(k + posición) de cada fuente."""
    merged: dict[str, dict[str, Any]] = {}
    for rows in by_source.values():
        for position, row in enumerate(rows, start=1):
            key = str(row.get("id") or hashlib.sha1(str(row).encode()).hexdigest())
            item = merged.setdefault(key, {
                "id": key,
                "content": str(row.get("content") or ""),
                "source": str(
                    row.get("source") or row.get("document_title") or "Documento interno"
                ),
                "section": row.get("section") or (row.get("metadata") or {}).get("section"),
                "rrf": 0.0,
            })
            item["rrf"] += 1.0 / (k + position)
    ranked = sorted(merged.values(), key=lambda item: item["rrf"], reverse=True)[:limit]
    for item in ranked:
        item.pop("rrf", None)
    return ranked


_retriever: HybridRetriever | None = None


def get_hybrid_retriever() -> HybridRetriever:
    global _retriever
    if _retriever is None:
        _retriever = HybridRetriever()
    return _retriever

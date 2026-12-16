#!/usr/bin/env python3
"""Indexa la base de conocimiento de un negocio en Supabase (pgvector + FTS).

Por defecto lee knowledge/docs/comun y knowledge/docs/<negocio>, la misma
fuente que la búsqueda local del asistente. Cada sección `##` es un bloque
completo con sus metadatos (documento, sección, negocio, tipo, estado), no
un corte fijo de 900 caracteres que parte una respuesta en dos. Solo
reindexa los documentos cuyo contenido cambió (checksum).

La API ya busca estos documentos en memoria sin este script; indexarlos en
Supabase suma la búsqueda vectorial cuando hay clave de embeddings.

Uso:
  python scripts/index_business_knowledge.py --tenant motoshop --dry-run
  python scripts/index_business_knowledge.py --tenant motoshop
  python scripts/index_business_knowledge.py --tenant motoshop --source-dir otra/carpeta
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any

import httpx

from motoshop_api.config import settings
from motoshop_api.llm.knowledge_base import knowledge_dir, split_sections

EMBEDDING_DIMENSIONS = 1536


def section_chunks(text: str, source: str) -> list[dict[str, Any]]:
    """Una fila por sección `##`, con el título dentro del texto indexado."""
    rows = []
    for section in split_sections(text, source):
        meta = section.metadata
        rows.append({
            "content": f"{section.heading}\n\n{section.content}",
            "metadata": {
                "section": section.heading,
                "documento": section.title,
                "negocio": meta.get("negocio"),
                "tipo": meta.get("tipo"),
                "estado": meta.get("estado", "vigente"),
                "actualizado": str(meta.get("actualizado") or ""),
                "checksum": section.checksum,
            },
        })
    return rows


def source_files(tenant: str, source_dir: Path | None) -> list[tuple[Path, str]]:
    if source_dir is not None:
        return [(p, p.relative_to(source_dir).as_posix())
                for p in sorted(source_dir.rglob("*")) if p.suffix.lower() in {".md", ".txt"}]
    root = knowledge_dir() / "docs"
    files = []
    for folder in ("comun", tenant):
        base = root / folder
        if base.is_dir():
            files += [(p, p.relative_to(root).as_posix()) for p in sorted(base.rglob("*.md"))]
    return files


def embed(client: httpx.Client, content: str) -> list[float] | None:
    if not settings.embedding_api_base or not settings.embedding_api_key:
        return None
    response = client.post(
        f"{settings.embedding_api_base.rstrip('/')}/embeddings",
        headers={"Authorization": f"Bearer {settings.embedding_api_key}"},
        json={"model": settings.embedding_model, "input": content},
    )
    response.raise_for_status()
    vector = response.json()["data"][0]["embedding"]
    if len(vector) != EMBEDDING_DIMENSIONS:
        raise RuntimeError(
            f"El modelo devolvió {len(vector)} dimensiones; se requieren {EMBEDDING_DIMENSIONS}"
        )
    return vector


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", required=True, choices=("motoshop", "masvital"))
    parser.add_argument("--source-dir", type=Path, default=None,
                        help="Por defecto knowledge/docs/{comun,<negocio>}")
    parser.add_argument("--dry-run", action="store_true",
                        help="Muestra las secciones que se indexarían, sin escribir nada")
    args = parser.parse_args()
    if args.source_dir is not None and not args.source_dir.is_dir():
        raise SystemExit(f"No existe el directorio: {args.source_dir}")
    files = source_files(args.tenant, args.source_dir)
    if args.dry_run:
        for path, source in files:
            for row in section_chunks(path.read_text(encoding="utf-8"), source):
                meta = row["metadata"]
                print(f"{source} | {meta['section']} | {meta['estado']} | {len(row['content'])} car.")
        return
    if not settings.supabase_url or not settings.supabase_service_key:
        raise SystemExit("SUPABASE_URL y SUPABASE_SERVICE_KEY son obligatorios")

    base = settings.supabase_url.rstrip("/")
    key = settings.supabase_service_key
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=30) as client:
        for path, source in files:
            raw = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(raw.encode()).hexdigest()
            existing = client.get(
                f"{base}/rest/v1/rag_documents",
                headers=headers,
                params={
                    "tenant_id": f"eq.{args.tenant}",
                    "source": f"eq.{source}",
                    "select": "id,checksum",
                },
            )
            existing.raise_for_status()
            existing_rows = existing.json()
            if existing_rows and existing_rows[0]["checksum"] == checksum:
                continue

            # Build every embedding before replacing the active document chunks.
            # A provider failure therefore leaves the previous index untouched.
            prepared: list[dict[str, Any]] = []
            for index, chunk in enumerate(section_chunks(raw, source)):
                prepared.append(
                    {
                        "tenant_id": args.tenant,
                        "content": chunk["content"],
                        "chunk_index": index,
                        "embedding": embed(client, chunk["content"]),
                        "metadata": chunk["metadata"],
                    }
                )

            if existing_rows:
                document_id = existing_rows[0]["id"]
                updated = client.patch(
                    f"{base}/rest/v1/rag_documents",
                    headers=headers,
                    params={"id": f"eq.{document_id}", "tenant_id": f"eq.{args.tenant}"},
                    json={"title": path.stem, "checksum": checksum},
                )
                updated.raise_for_status()
                deleted = client.delete(
                    f"{base}/rest/v1/rag_chunks",
                    headers=headers,
                    params={"document_id": f"eq.{document_id}", "tenant_id": f"eq.{args.tenant}"},
                )
                deleted.raise_for_status()
            else:
                document = client.post(
                    f"{base}/rest/v1/rag_documents",
                    headers={**headers, "Prefer": "return=representation"},
                    json={
                        "tenant_id": args.tenant,
                        "source": source,
                        "title": path.stem,
                        "checksum": checksum,
                    },
                )
                document.raise_for_status()
                document_id = document.json()[0]["id"]

            for row in prepared:
                row["document_id"] = document_id
            for offset in range(0, len(prepared), 100):
                inserted = client.post(
                    f"{base}/rest/v1/rag_chunks",
                    headers=headers,
                    json=prepared[offset : offset + 100],
                )
                inserted.raise_for_status()
            print(f"indexed {source} ({len(prepared)} chunks)")


if __name__ == "__main__":
    main()

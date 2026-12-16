"""Base de conocimiento del asistente: archivos versionados en el repo.

`motoshop-app/api/knowledge/` guarda lo que no está en las tablas:
- metricas.yaml: diccionario de métricas (capa semántica).
- ejemplos.yaml: ejemplos pregunta -> herramienta.
- docs/{comun,motoshop,masvital}/*.md: documentos por secciones `##`.

Los documentos se indexan en memoria por sección (no por bloques fijos de
900 caracteres): cada sección responde una pregunta y se recupera completa,
con su título, negocio, tipo y estado como metadatos. El índice se rehace
solo cuando cambia algún archivo (firma por ruta, tamaño y fecha), así que
un auto-pull con documentos nuevos se ve en la siguiente pregunta sin
reiniciar la API ni correr un script.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

import yaml

from motoshop_api.llm.lexical import BM25Index

_API_DIR = Path(__file__).resolve().parents[3]


def knowledge_dir() -> Path:
    override = os.environ.get("ASSISTANT_KNOWLEDGE_DIR", "").strip()
    return Path(override) if override else _API_DIR / "knowledge"


_yaml_cache: dict[Path, tuple[tuple[int, int], Any]] = {}
_yaml_lock = Lock()


def load_yaml(name: str) -> Any:
    """YAML de knowledge/ con caché por fecha y tamaño; vacío si no existe."""
    path = knowledge_dir() / name
    try:
        stat = path.stat()
    except OSError:
        return {}
    signature = (stat.st_mtime_ns, stat.st_size)
    with _yaml_lock:
        cached = _yaml_cache.get(path)
        if cached and cached[0] == signature:
            return cached[1]
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    with _yaml_lock:
        _yaml_cache[path] = (signature, data)
    return data


_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Section:
    id: str
    source: str          # ruta relativa a knowledge/docs
    title: str           # título del documento
    heading: str         # título de la sección
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def checksum(self) -> str:
        return hashlib.sha256(f"{self.heading}\n{self.content}".encode()).hexdigest()[:16]


def split_sections(text: str, source: str) -> list[Section]:
    """Documento Markdown -> secciones `##` con los metadatos del front matter."""
    metadata: dict[str, Any] = {}
    match = _FRONT_MATTER.match(text)
    if match:
        try:
            metadata = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            metadata = {}
        text = text[match.end():]
    title = str(metadata.get("titulo") or Path(source).stem)
    headings = list(_HEADING.finditer(text))
    sections: list[Section] = []
    if not headings:
        body = text.strip()
        if body:
            sections.append(Section(f"{source}#0", source, title, title, body, metadata))
        return sections
    intro = text[: headings[0].start()].strip()
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        body = text[heading.end():end].strip()
        if index == 0 and intro and not intro.startswith("#"):
            body = f"{intro}\n\n{body}"
        if body:
            sections.append(
                Section(f"{source}#{index}", source, title, heading.group(1).strip(), body, metadata)
            )
    return sections


def _doc_files(tenant_id: str) -> list[Path]:
    root = knowledge_dir() / "docs"
    files: list[Path] = []
    for folder in ("comun", tenant_id):
        base = root / folder
        if base.is_dir():
            files.extend(sorted(p for p in base.rglob("*.md") if p.is_file()))
    return files


class LocalKnowledgeIndex:
    """BM25 por sección sobre knowledge/docs/{comun,<negocio>}."""

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self._signature: tuple = ()
        self._sections: dict[str, Section] = {}
        self._index = BM25Index()
        self._lock = Lock()

    def _current_signature(self) -> tuple:
        signature = []
        for path in _doc_files(self.tenant_id):
            try:
                stat = path.stat()
            except OSError:
                continue
            signature.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(signature)

    def refresh(self) -> bool:
        """Reindexa si cambió algún archivo. Devuelve True si reindexó."""
        signature = self._current_signature()
        if signature == self._signature:
            return False
        root = knowledge_dir() / "docs"
        sections: dict[str, Section] = {}
        for path_str, _, _ in signature:
            path = Path(path_str)
            source = path.relative_to(root).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for section in split_sections(text, source):
                sections[section.id] = section
        index = BM25Index.build(
            # El título de la sección cuenta doble: es la pregunta que responde.
            (s.id, f"{s.heading} {s.heading} {s.title} {s.content}")
            for s in sections.values()
        )
        with self._lock:
            self._sections = sections
            self._index = index
            self._signature = signature
        return True

    def sections(self) -> list[Section]:
        self.refresh()
        return list(self._sections.values())

    def search(self, query: str, limit: int = 4) -> list[tuple[Section, float]]:
        self.refresh()
        with self._lock:
            ranked = self._index.search(query, limit=limit)
            return [(self._sections[item_id], score) for item_id, score in ranked]


_indexes: dict[str, LocalKnowledgeIndex] = {}


def local_index(tenant_id: str) -> LocalKnowledgeIndex:
    index = _indexes.get(tenant_id)
    if index is None:
        index = _indexes[tenant_id] = LocalKnowledgeIndex(tenant_id)
    return index


def section_payload(section: Section, score: float | None = None) -> dict[str, Any]:
    meta = section.metadata
    payload = {
        "fuente": f"knowledge/docs/{section.source}",
        "documento": section.title,
        "seccion": section.heading,
        "contenido": section.content,
        "negocio": meta.get("negocio"),
        "tipo": meta.get("tipo"),
        "estado": meta.get("estado", "vigente"),
        "actualizado": str(meta.get("actualizado") or ""),
    }
    if score is not None:
        payload["puntaje"] = round(float(score), 3)
    if payload["estado"] == "borrador":
        payload["advertencia"] = (
            "Documento en borrador: el dueño aún no confirmó esta política; "
            "no la presentes como regla vigente."
        )
    return payload

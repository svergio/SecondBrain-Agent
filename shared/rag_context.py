from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rag.config import load_config as load_rag_config
from rag.retriever import retrieve_context
from rag.types import RetrievalResult


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RagContextOptions:
    enabled: bool = True
    top_k: int = 6
    max_snippet_chars: int = 900
    max_total_chars: int = 5500
    rag_config_path: Path | None = None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def load_rag_context_options(raw_data: dict[str, Any] | None = None) -> RagContextOptions:
    raw = raw_data or {}
    rag_path = raw.get("rag_config_path")
    return RagContextOptions(
        enabled=bool(raw.get("rag_context_enabled", _env_bool("RAG_CONTEXT_ENABLED", True))),
        top_k=int(raw.get("rag_context_top_k", os.getenv("RAG_CONTEXT_TOP_K", "6"))),
        max_snippet_chars=int(raw.get("rag_context_max_snippet_chars", 900)),
        max_total_chars=int(raw.get("rag_context_max_total_chars", 5500)),
        rag_config_path=Path(rag_path) if rag_path else None,
    )


def _format_hits(hits: list[RetrievalResult], options: RagContextOptions) -> str:
    lines: list[str] = []
    total = 0
    for index, hit in enumerate(hits, start=1):
        snippet = hit.text.strip().replace("\r\n", "\n")
        if len(snippet) > options.max_snippet_chars:
            snippet = snippet[: options.max_snippet_chars] + "..."
        distance = f"{hit.distance:.4f}" if hit.distance is not None else "n/a"
        block = (
            f"{index}. [[{hit.note_title or Path(hit.source_path).stem}]]\n"
            f"   path: {hit.source_path}\n"
            f"   distance: {distance}\n"
            f"   excerpt: {snippet}"
        )
        if total + len(block) > options.max_total_chars:
            break
        lines.append(block)
        total += len(block)
    return "\n".join(lines)


def retrieve_vault_context_block(
    query: str,
    *,
    options: RagContextOptions | None = None,
    header: str = "Related vault context (semantic RAG, do not paste verbatim):",
) -> str:
    cfg = options or load_rag_context_options()
    if not cfg.enabled:
        return ""
    query = query.strip()
    if not query:
        return ""

    try:
        rag_cfg = load_rag_config(cfg.rag_config_path)
        hits = retrieve_context(query, top_k=cfg.top_k, config=rag_cfg)
    except Exception as exc:
        LOGGER.warning("RAG context retrieval skipped: %s", exc)
        return ""

    if not hits:
        return ""

    body = _format_hits(hits, cfg)
    if not body:
        return ""
    return f"{header}\n{body}"

from __future__ import annotations

import math

from rag.config import RagConfig, load_config
from rag.smart_connections.embed_query import embed_query
from rag.smart_connections.loader import load_smart_sources
from rag.types import RetrievalResult


def _cosine_similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if not left or not right or len(left) != len(right):
        return -1.0
    left_norm = math.sqrt(sum(item * item for item in left))
    right_norm = math.sqrt(sum(item * item for item in right))
    if left_norm <= 0.0 or right_norm <= 0.0:
        return -1.0
    dot = sum(a * b for a, b in zip(left, right))
    return dot / (left_norm * right_norm)


def retrieve_context(
    query: str,
    *,
    top_k: int | None = None,
    config: RagConfig | None = None,
) -> list[RetrievalResult]:
    cfg = config or load_config()
    query_vec = embed_query(query, cfg)
    if not query_vec:
        return []

    sources = load_smart_sources(cfg)
    if not sources:
        return []

    scored: list[tuple[float, RetrievalResult]] = []
    for source in sources:
        similarity = _cosine_similarity(query_vec, source.vector)
        if similarity < -0.5:
            continue
        scored.append(
            (
                similarity,
                RetrievalResult(
                    text=source.text,
                    source_path=source.source_path,
                    note_title=source.note_title,
                    headings_path=source.headings_path,
                    tags=source.tags,
                    distance=max(0.0, 1.0 - similarity),
                ),
            )
        )

    if not scored:
        return []
    scored.sort(key=lambda item: item[0], reverse=True)
    limit = top_k or cfg.top_k
    return [item[1] for item in scored[:limit]]

from __future__ import annotations

from rag.config import RagConfig
from rag.smart_connections.retriever import retrieve_context as retrieve_smart_context
from rag.types import RetrievalResult


def retrieve_context(
    query: str,
    *,
    top_k: int | None = None,
    config: RagConfig | None = None,
) -> list[RetrievalResult]:
    return retrieve_smart_context(
        query,
        top_k=top_k,
        config=config,
    )

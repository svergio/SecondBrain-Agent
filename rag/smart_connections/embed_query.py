from __future__ import annotations

from functools import lru_cache
import logging

from fastembed import TextEmbedding

from rag.config import RagConfig

LOGGER = logging.getLogger(__name__)

FALLBACK_MODEL_KEY = "BAAI/bge-small-en-v1.5"


@lru_cache(maxsize=8)
def _embedding_model(model_key: str) -> TextEmbedding:
    return TextEmbedding(model_name=model_key)


def embed_query(query: str, cfg: RagConfig) -> tuple[float, ...]:
    query = query.strip()
    if not query:
        return ()
    model_key = cfg.embedding_model_key
    try:
        model = _embedding_model(model_key)
    except ValueError:
        LOGGER.warning(
            "Model %s is not supported by fastembed, fallback to %s",
            model_key,
            FALLBACK_MODEL_KEY,
        )
        model = _embedding_model(FALLBACK_MODEL_KEY)
    vectors = list(model.embed([query]))
    if not vectors:
        return ()
    vector = vectors[0]
    return tuple(float(item) for item in vector.tolist())

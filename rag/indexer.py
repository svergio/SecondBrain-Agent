from __future__ import annotations

import logging

from rag.config import RagConfig, load_config
from rag.smart_connections.sync import ensure_index_ready, take_snapshot, wait_for_reindex


LOGGER = logging.getLogger(__name__)


def index_vault(config: RagConfig | None = None, *, reset: bool = False) -> int:
    cfg = config or load_config()
    baseline = take_snapshot(cfg) if reset else None
    current = ensure_index_ready(cfg)
    if baseline is not None:
        try:
            current = wait_for_reindex(cfg, baseline=baseline)
        except TimeoutError as exc:
            LOGGER.warning("%s", exc)
    LOGGER.info(
        "Smart Connections indexed sources: %s (latest_mtime=%s)",
        current.sources_count,
        current.newest_mtime,
    )
    return current.sources_count

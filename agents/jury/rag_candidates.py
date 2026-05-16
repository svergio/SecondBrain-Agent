from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agents.jury.config import JuryConfig
from agents.jury.graph import NoteGraph, NoteNode
from agents.jury.metrics import orphan_score, stale_days
from agents.jury.types import ReviewCandidate
from rag.config import RagConfig, load_config as load_rag_config
from rag.retriever import retrieve_context
from rag.smart_connections.loader import list_indexed_source_paths


LOGGER = logging.getLogger(__name__)


def _nodes_by_path(graph: NoteGraph) -> dict[str, NoteNode]:
    return {str(node.path.resolve()): node for node in graph.notes}


def _resolve_note_path(raw_path: str, nodes: dict[str, NoteNode]) -> NoteNode | None:
    if not raw_path.strip():
        return None
    resolved = str(Path(raw_path).expanduser().resolve())
    return nodes.get(resolved)


def _list_indexed_source_paths(rag_cfg: RagConfig) -> list[str]:
    return list_indexed_source_paths(rag_cfg)


def _append_rag_hit(signals: dict[str, Any], hit: dict[str, Any]) -> None:
    hits = signals.setdefault("rag_hits", [])
    if not isinstance(hits, list):
        hits = []
        signals["rag_hits"] = hits
    hits.append(hit)


def _upsert_rag_candidate(
    by_path: dict[str, ReviewCandidate],
    node: NoteNode,
    *,
    reason: str,
    hit: dict[str, Any],
    heuristic_action: str | None = None,
) -> None:
    key = str(node.path.resolve())
    existing = by_path.get(key)
    if existing:
        _append_rag_hit(existing.signals, hit)
        if not existing.heuristic_action and heuristic_action:
            by_path[key] = ReviewCandidate(
                node=existing.node,
                signals=existing.signals,
                heuristic_action=heuristic_action,
                heuristic_reason=reason,
            )
        return

    signals: dict[str, Any] = {
        "incoming_links": list(node.incoming),
        "outgoing_links": list(node.outgoing),
        "orphan_score": round(orphan_score(node), 2),
        "stale_days": stale_days(node),
        "rag_hits": [hit],
    }
    by_path[key] = ReviewCandidate(
        node=node,
        signals=signals,
        heuristic_action=heuristic_action,
        heuristic_reason=reason,
    )


def collect_rag_candidates(
    graph: NoteGraph,
    config: JuryConfig,
    *,
    existing: dict[str, ReviewCandidate] | None = None,
) -> tuple[dict[str, ReviewCandidate], dict[str, int]]:
    stats = {"probe_hits": 0, "index_catalog": 0, "queries_run": 0}
    by_path: dict[str, ReviewCandidate] = dict(existing or {})
    nodes = _nodes_by_path(graph)

    try:
        rag_cfg = load_rag_config(config.rag_config_path)
    except Exception as exc:
        LOGGER.warning("Jury RAG config load failed: %s", exc)
        return by_path, stats

    for query in config.rag_probe_queries:
        query = query.strip()
        if not query:
            continue
        stats["queries_run"] += 1
        try:
            hits = retrieve_context(
                query,
                top_k=config.rag_top_k_per_query,
                config=rag_cfg,
            )
        except Exception as exc:
            LOGGER.warning("Jury RAG probe failed for %r: %s", query, exc)
            continue

        for item in hits:
            node = _resolve_note_path(item.source_path, nodes)
            if node is None:
                continue
            stats["probe_hits"] += 1
            hit = {
                "query": query,
                "distance": item.distance,
                "snippet": item.text[:400],
                "headings_path": item.headings_path,
            }
            action = None
            if item.distance is not None and item.distance <= config.rag_probe_distance_max:
                action = "flag_for_review"
            reason = f"rag probe: {query[:80]}"
            if item.distance is not None:
                reason += f" (distance={item.distance:.4f})"
            _upsert_rag_candidate(
                by_path,
                node,
                reason=reason,
                hit=hit,
                heuristic_action=action,
            )

    if config.rag_index_full_pass:
        indexed_paths = _list_indexed_source_paths(rag_cfg)
        added = 0
        for path_key in indexed_paths:
            if config.rag_full_pass_max_notes > 0 and added >= config.rag_full_pass_max_notes:
                break
            if path_key in by_path:
                continue
            node = nodes.get(path_key)
            if node is None:
                continue
            stats["index_catalog"] += 1
            added += 1
            _upsert_rag_candidate(
                by_path,
                node,
                reason="rag index catalog (full vault pass)",
                hit={"source": "index_catalog"},
                heuristic_action="flag_for_review",
            )

    return by_path, stats

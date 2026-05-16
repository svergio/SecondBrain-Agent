from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import logging

from agents.jury.config import JuryConfig
from agents.jury.graph import NoteGraph
from agents.jury.metrics import orphan_score, stale_days
from agents.jury.rag_candidates import collect_rag_candidates
from agents.jury.types import ReviewCandidate


LOGGER = logging.getLogger(__name__)


def collect_review_candidates(graph: NoteGraph, config: JuryConfig) -> tuple[list[ReviewCandidate], dict[str, int]]:
    by_path: dict[str, ReviewCandidate] = {}
    rag_stats: dict[str, int] = {}

    for node in graph.notes:
        signals: dict[str, Any] = {
            "incoming_links": list(node.incoming),
            "outgoing_links": list(node.outgoing),
        }
        action: str | None = None
        reason = ""

        score = orphan_score(node)
        days = stale_days(node)
        signals["orphan_score"] = round(score, 2)
        signals["stale_days"] = days

        ranked: list[tuple[str, str]] = []
        if score >= config.orphan_threshold:
            ranked.append(("move_to_raw", f"heuristic orphan_score={score:.2f}"))
        if days >= config.stale_days:
            ranked.append(("move_to_archive", f"heuristic stale_days={days}"))
        priority = {"move_to_archive": 2, "move_to_raw": 1}
        if ranked:
            action, reason = max(ranked, key=lambda item: priority.get(item[0], 0))

        if action:
            key = str(node.path.resolve())
            by_path[key] = ReviewCandidate(
                node=node,
                signals=signals,
                heuristic_action=action,
                heuristic_reason=reason,
            )

    for group in graph.duplicates.values():
        keeper = group[0]
        for duplicate in group[1:]:
            key = str(duplicate.path.resolve())
            signals = {
                "duplicate_group_title": keeper.title,
                "keeper_path": str(keeper.path),
                "incoming_links": list(duplicate.incoming),
                "outgoing_links": list(duplicate.outgoing),
                "stale_days": stale_days(duplicate),
                "orphan_score": orphan_score(duplicate),
            }
            by_path[key] = ReviewCandidate(
                node=duplicate,
                signals=signals,
                heuristic_action="delete",
                heuristic_reason=f"heuristic duplicate_of={keeper.path}",
            )

    if config.rag_enabled:
        try:
            merged, rag_stats = collect_rag_candidates(graph, config, existing=by_path)
            by_path = merged
            LOGGER.info(
                "Jury RAG candidates: probes=%s probe_hits=%s index_catalog=%s total=%s",
                rag_stats.get("queries_run", 0),
                rag_stats.get("probe_hits", 0),
                rag_stats.get("index_catalog", 0),
                len(by_path),
            )
        except Exception as exc:
            LOGGER.warning("Jury RAG candidate discovery failed: %s", exc)

    ordered = sorted(by_path.values(), key=lambda item: str(item.node.path))
    return ordered[: config.max_candidates_per_run], rag_stats


def evaluate_graph_heuristic(graph: NoteGraph, config: JuryConfig) -> dict[str, Any]:
    candidates, _rag_stats = collect_review_candidates(graph, config)
    actions = [
        {
            "action": item.heuristic_action or "flag_for_review",
            "path": str(item.node.path),
            "reason": item.heuristic_reason,
        }
        for item in candidates
        if item.heuristic_action
    ]
    orphan_count = sum(1 for item in candidates if item.heuristic_action == "move_to_raw")
    stale_count = sum(1 for item in candidates if item.heuristic_action == "move_to_archive")
    duplicate_count = sum(1 for item in candidates if item.heuristic_action == "delete")
    return {
        "summary": {
            "orphans": orphan_count,
            "stale": stale_count,
            "duplicates": duplicate_count,
            "total_notes": len(graph.notes),
            "actions": len(actions),
            "mode": "heuristic_fallback",
        },
        "findings": [],
        "actions": actions[: config.max_actions_per_run],
    }

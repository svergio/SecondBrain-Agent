from __future__ import annotations

import json
import logging
import os
from typing import Any

from agents.jury.config import JuryConfig
from agents.jury.graph import NoteGraph
from agents.jury.metrics import orphan_score, stale_days
from agents.jury.types import ReviewCandidate
from shared.llm_backend import chat_text
from shared.llm_json import extract_json_object
from shared.rag_context import retrieve_vault_context_block


LOGGER = logging.getLogger(__name__)

ALLOWED_ACTIONS = frozenset(
    {"move_to_raw", "move_to_archive", "delete", "flag_for_review", "skip"}
)


def _read_rules(config: JuryConfig) -> str:
    if not config.rules_path.exists():
        raise FileNotFoundError(f"Rules file not found: {config.rules_path}")
    return config.rules_path.read_text(encoding="utf-8")


def _truncate_body(body: str, limit: int) -> str:
    text = body.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[truncated for jury review]"


def _candidate_payload(candidate: ReviewCandidate, config: JuryConfig) -> dict[str, Any]:
    node = candidate.node
    return {
        "path": str(node.path),
        "title": node.title,
        "body": _truncate_body(node.body, config.max_note_body_chars),
        "graph_signals": {
            **candidate.signals,
            "orphan_score": round(orphan_score(node), 2),
            "stale_days": stale_days(node),
        },
        "heuristic_suggestion": {
            "action": candidate.heuristic_action,
            "reason": candidate.heuristic_reason,
        },
    }


def _normalize_finding(item: dict[str, Any]) -> dict[str, Any] | None:
    path = str(item.get("path", "")).strip()
    if not path:
        return None
    return {
        "path": path,
        "verdict": str(item.get("verdict", "review")).strip() or "review",
        "content_quality": str(item.get("content_quality", "unknown")).strip() or "unknown",
        "atomicity": str(item.get("atomicity", "unknown")).strip() or "unknown",
        "summary": str(item.get("summary", "")).strip(),
        "issues": [str(x).strip() for x in item.get("issues", []) if str(x).strip()],
    }


def _normalize_action(item: dict[str, Any]) -> dict[str, str] | None:
    path = str(item.get("path", "")).strip()
    action = str(item.get("action", "")).strip()
    reason = str(item.get("reason", "")).strip()
    if not path or action not in ALLOWED_ACTIONS or action in {"skip", "flag_for_review"}:
        return None
    if action == "delete" and "duplicate" not in reason.lower():
        return None
    return {"action": action, "path": path, "reason": reason or "llm jury decision"}


def _merge_llm_batches(
    parsed_batches: list[dict[str, Any]],
    *,
    max_actions: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    actions: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    for batch in parsed_batches:
        for raw in batch.get("findings", []):
            if not isinstance(raw, dict):
                continue
            finding = _normalize_finding(raw)
            if finding:
                findings.append(finding)
        for raw in batch.get("actions", []):
            if not isinstance(raw, dict):
                continue
            action = _normalize_action(raw)
            if not action or action["path"] in seen_paths:
                continue
            seen_paths.add(action["path"])
            actions.append(action)

    return findings, actions[:max_actions]


def evaluate_with_llm(
    graph: NoteGraph,
    candidates: list[ReviewCandidate],
    config: JuryConfig,
) -> dict[str, Any]:
    if not candidates:
        return {
            "summary": {
                "orphans": 0,
                "stale": 0,
                "duplicates": 0,
                "total_notes": len(graph.notes),
                "actions": 0,
                "mode": "llm",
                "candidates_reviewed": 0,
            },
            "findings": [],
            "actions": [],
        }

    rules = _read_rules(config)
    system_prompt = (
        f"{rules}\n\n"
        "You are the Jury agent. Read each note body and validate content quality, "
        "atomicity, relevance, and staleness. Use graph_signals, rag_hits, and "
        "heuristic_suggestion as hints only; ground verdicts in the note text.\n"
        "Return strict JSON with keys: findings (array), actions (array). "
        "No markdown outside JSON."
    )
    provider = os.getenv("LLM_PROVIDER", config.llm_provider).strip().lower()
    parsed_batches: list[dict[str, Any]] = []

    batch_size = max(1, config.max_notes_per_llm_batch)
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        payload = {
            "vault_note_count": len(graph.notes),
            "batch_index": start // batch_size + 1,
            "notes": [_candidate_payload(item, config) for item in batch],
        }
        titles = " ".join(item.node.title for item in batch)[:2000]
        rag_block = retrieve_vault_context_block(
            titles,
            options=config.rag_context,
            header="Related vault notes for cross-check (RAG):",
        )
        user_prompt = (
            "Review these vault notes and return findings plus proposed actions.\n"
            f"{json.dumps(payload, ensure_ascii=False)}"
        )
        if rag_block:
            user_prompt += "\n\n" + rag_block
        output = chat_text(
            provider=provider,
            model=config.ollama_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=config.temperature,
            ollama_host=config.ollama_host,
        )
        parsed_batches.append(extract_json_object(output))

    findings, actions = _merge_llm_batches(parsed_batches, max_actions=config.max_actions_per_run)
    orphan_count = sum(1 for item in actions if item["action"] == "move_to_raw")
    stale_count = sum(1 for item in actions if item["action"] == "move_to_archive")
    duplicate_count = sum(1 for item in actions if item["action"] == "delete")
    return {
        "summary": {
            "orphans": orphan_count,
            "stale": stale_count,
            "duplicates": duplicate_count,
            "total_notes": len(graph.notes),
            "actions": len(actions),
            "mode": "llm",
            "candidates_reviewed": len(candidates),
        },
        "findings": findings,
        "actions": actions,
    }

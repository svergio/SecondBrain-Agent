from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import frontmatter

from agents.cleaner.config import CleanerConfig
from shared.llm_backend import chat_text
from shared.llm_json import extract_json_object
from shared.rag_context import retrieve_vault_context_block


LOGGER = logging.getLogger(__name__)

EXECUTABLE_ACTIONS = frozenset({"move_to_raw", "move_to_archive", "delete"})


def _read_rules(config: CleanerConfig) -> str:
    if not config.rules_path.exists():
        raise FileNotFoundError(f"Rules file not found: {config.rules_path}")
    return config.rules_path.read_text(encoding="utf-8")


def _load_note_body(path: Path, max_chars: int) -> str:
    if not path.exists():
        return ""
    post = frontmatter.loads(path.read_text(encoding="utf-8", errors="replace"))
    body = str(post.content).strip()
    if len(body) <= max_chars:
        return body
    return body[:max_chars] + "\n\n[truncated for cleaner review]"


def _finding_for_path(report: dict[str, Any], path: str) -> dict[str, Any] | None:
    for item in report.get("findings", []):
        if isinstance(item, dict) and str(item.get("path", "")).strip() == path:
            return item
    return None


def _normalize_decision(item: dict[str, Any]) -> dict[str, Any] | None:
    path = str(item.get("path", "")).strip()
    final_action = str(item.get("final_action", "")).strip()
    if not path:
        return None
    execute = bool(item.get("execute", final_action in EXECUTABLE_ACTIONS))
    if final_action in {"skip", "flag_for_review"}:
        execute = False
    if final_action not in EXECUTABLE_ACTIONS | {"skip", "flag_for_review"}:
        return None
    return {
        "path": path,
        "jury_action": str(item.get("jury_action", "")).strip(),
        "final_action": final_action,
        "execute": execute,
        "reason": str(item.get("reason", "")).strip() or "cleaner llm decision",
    }


def resolve_actions_with_llm(
    report: dict[str, Any],
    actions: list[dict[str, str]],
    config: CleanerConfig,
) -> list[dict[str, Any]]:
    if not actions:
        return []

    rules = _read_rules(config)
    system_prompt = (
        f"{rules}\n\n"
        "You are the Cleaner agent. Read each note and Jury context, then confirm actions.\n"
        "Return strict JSON with key decisions (array). No markdown outside JSON."
    )
    provider = os.getenv("LLM_PROVIDER", config.llm_provider).strip().lower()
    decisions: list[dict[str, Any]] = []
    batch_size = max(1, config.max_actions_per_llm_batch)

    for start in range(0, len(actions), batch_size):
        batch = actions[start : start + batch_size]
        payload_items = []
        for action in batch:
            path = Path(action["path"])
            payload_items.append(
                {
                    "path": action["path"],
                    "jury_action": action.get("action", ""),
                    "jury_reason": action.get("reason", ""),
                    "jury_finding": _finding_for_path(report, action["path"]),
                    "note_body": _load_note_body(path, config.max_note_body_chars),
                }
            )
        query = " ".join(
            f"{item.get('jury_action', '')} {item.get('jury_reason', '')} {item.get('note_body', '')[:500]}"
            for item in payload_items
        )[:2500]
        rag_block = retrieve_vault_context_block(
            query,
            options=config.rag_context,
            header="Related vault context for cleaner decisions (RAG):",
        )
        user_prompt = (
            "Confirm or override these Jury actions after reading each note.\n"
            f"{json.dumps({'items': payload_items}, ensure_ascii=False)}"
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
        parsed = extract_json_object(output)
        for raw in parsed.get("decisions", []):
            if not isinstance(raw, dict):
                continue
            decision = _normalize_decision(raw)
            if decision:
                decisions.append(decision)

    if decisions:
        return decisions

    return [
        {
            "path": action["path"],
            "jury_action": action.get("action", ""),
            "final_action": action.get("action", ""),
            "execute": action.get("action", "") in EXECUTABLE_ACTIONS,
            "reason": "cleaner passthrough (no llm decisions parsed)",
        }
        for action in actions
    ]

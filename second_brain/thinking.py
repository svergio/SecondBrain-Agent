from __future__ import annotations

import json
from typing import Any


class SequentialThinkingSession:
    """In-process sequential-thinking store for one agent run."""

    def __init__(self) -> None:
        self.thought_history: list[dict[str, Any]] = []
        self.branches: dict[str, list[dict[str, Any]]] = {}

    def process(self, data: dict[str, Any]) -> str:
        thought = str(data.get("thought") or "").strip()
        if not thought:
            raise ValueError("thought is required")
        thought_number = int(data.get("thoughtNumber") or 1)
        total_thoughts = int(data.get("totalThoughts") or thought_number)
        next_needed = bool(data.get("nextThoughtNeeded"))
        if thought_number > total_thoughts:
            total_thoughts = thought_number

        entry = {
            "thought": thought,
            "thoughtNumber": thought_number,
            "totalThoughts": total_thoughts,
            "nextThoughtNeeded": next_needed,
            "isRevision": bool(data.get("isRevision", False)),
            "revisesThought": data.get("revisesThought"),
            "branchFromThought": data.get("branchFromThought"),
            "branchId": data.get("branchId"),
            "needsMoreThoughts": data.get("needsMoreThoughts"),
        }
        self.thought_history.append(entry)
        branch_id = data.get("branchId")
        branch_from = data.get("branchFromThought")
        if branch_id and branch_from:
            self.branches.setdefault(str(branch_id), []).append(entry)

        payload = {
            "thoughtNumber": thought_number,
            "totalThoughts": total_thoughts,
            "nextThoughtNeeded": next_needed,
            "branches": sorted(self.branches.keys()),
            "thoughtHistoryLength": len(self.thought_history),
            "latestThoughtPreview": thought[:300],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agents.jury.graph import NoteNode


@dataclass(frozen=True)
class ReviewCandidate:
    node: NoteNode
    signals: dict[str, Any]
    heuristic_action: str | None
    heuristic_reason: str

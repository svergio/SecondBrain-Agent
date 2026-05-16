from __future__ import annotations

from datetime import datetime, timezone

from agents.jury.graph import NoteNode


def orphan_score(node: NoteNode) -> float:
    no_incoming = len(node.incoming) == 0
    no_outgoing = len(node.outgoing) == 0
    if no_incoming and no_outgoing:
        return 1.0
    if no_incoming or no_outgoing:
        return 0.8
    return 0.0


def stale_days(node: NoteNode) -> int:
    now = datetime.now(timezone.utc).timestamp()
    return int(max(0, (now - node.modified_ts) // 86_400))

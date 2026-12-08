"""Second-brain shared stack: LangGraph harness + Obsidian REST + SearXNG + sequentialthinking."""

from __future__ import annotations

from typing import TYPE_CHECKING

__all__ = ["SequentialThinkingSession", "health_status", "run_agent_loop"]

if TYPE_CHECKING:
    from .harness import health_status, run_agent_loop
    from .thinking import SequentialThinkingSession


def __getattr__(name: str):
    if name in ("health_status", "run_agent_loop"):
        from .harness import health_status, run_agent_loop

        return health_status if name == "health_status" else run_agent_loop
    if name == "SequentialThinkingSession":
        from .thinking import SequentialThinkingSession

        return SequentialThinkingSession
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

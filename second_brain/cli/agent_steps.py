from __future__ import annotations

from typing import Any


def reduce_step_events(
    stamps: list[tuple[float, dict[str, Any]]],
    *,
    end: float | None = None,
) -> list[dict[str, Any]]:
    if not stamps:
        return []
    rows: list[dict[str, Any]] = []
    for i, (t0, ev) in enumerate(stamps):
        if i + 1 < len(stamps):
            elapsed = stamps[i + 1][0] - t0
            running = False
        elif end is not None:
            elapsed = end - t0
            running = False
        else:
            elapsed = None
            running = True
        phase = str(ev.get("phase") or "")
        label = "thinking" if phase == "llm" else str(ev.get("tool") or "tool")
        rows.append(
            {
                "label": label,
                "step": int(ev.get("step") or 0),
                "max_steps": int(ev.get("max_steps") or 0),
                "elapsed": elapsed,
                "running": running,
            }
        )
    return rows
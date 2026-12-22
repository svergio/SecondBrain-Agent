from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.console import RenderableType
from rich.panel import Panel
from rich.text import Text

from ..hybrid_checklist import _MARK, in_progress_step, load_plan

_STATUS_STYLE = {
    "done": "green",
    "in_progress": "yellow",
    "failed": "red",
    "pending": "dim",
}


def plan_is_active(plan: dict[str, Any]) -> bool:
    return bool(plan.get("active")) and bool(plan.get("steps"))


def plan_state(vault: Path | None = None) -> str:
    from .. import config
    from .agents_list import scan_locks

    live, _stale = scan_locks(vault if vault is not None else config.vault_root())
    return "running" if live else "paused"


def plan_summary_line(plan: dict[str, Any] | None, *, vault: Path | None = None) -> str:
    data = plan if plan is not None else load_plan(vault)
    if not plan_is_active(data):
        return ""
    steps = list(data.get("steps") or [])
    cur = in_progress_step(data)
    if cur:
        idx = next((i for i, s in enumerate(steps) if s.get("status") == "in_progress"), 0)
        title = str(cur.get("title") or "").strip()
        return f"plan ({plan_state(vault)}): step {idx + 1}/{len(steps)} in_progress: {title}"
    done = sum(1 for s in steps if s.get("status") == "done")
    return f"plan ({plan_state(vault)}): {done}/{len(steps)} done"


def _status_text(vault: Path | None) -> str:
    state = plan_state(vault)
    return state if state == "running" else "paused (no orchestrator running)"


def _step_lines(plan: dict[str, Any], *, compact: bool, plain: bool) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for step in list(plan.get("steps") or []):
        st = str(step.get("status") or "pending")
        mark = _MARK.get(st, "[ ]")
        title = str(step.get("title") or "")
        evidence = str(step.get("evidence") or "").strip()
        line = f"{mark} {title}"
        ev = ""
        if not compact and evidence and st in ("in_progress", "failed"):
            ev = evidence[:200]
        rows.append((st, line, ev))
    return rows


def format_plan_plain(plan: dict[str, Any] | None = None, *, vault: Path | None = None, compact: bool = False) -> str:
    data = plan if plan is not None else load_plan(vault)
    if not plan_is_active(data):
        return "no active plan"
    lines: list[str] = []
    task = str(data.get("task") or "").strip()
    if task:
        lines.append(f"task: {task}")
    pid = str(data.get("plan_id") or "").strip()
    if pid:
        lines.append(f"plan_id: {pid}")
    lines.append(f"status: {_status_text(vault)}")
    lines.append("")
    for st, line, ev in _step_lines(data, compact=compact, plain=True):
        lines.append(line)
        if ev:
            lines.append(f"    {ev}")
    return "\n".join(lines)


def render_plan_rich(plan: dict[str, Any] | None = None, *, vault: Path | None = None, compact: bool = False) -> RenderableType:
    data = plan if plan is not None else load_plan(vault)
    if not plan_is_active(data):
        return Text("no active plan", style="dim")
    body = Text()
    task = str(data.get("task") or "").strip()
    if task:
        body.append(f"task: {task}\n", style="bold")
    pid = str(data.get("plan_id") or "").strip()
    state = _status_text(vault)
    status_style = "dim" if state == "running" else "bold yellow"
    if pid:
        body.append(f"plan_id: {pid}  ", style="dim")
    body.append(f"status: {state}\n", style=status_style)
    body.append("\n")
    for st, line, ev in _step_lines(data, compact=compact, plain=False):
        style = _STATUS_STYLE.get(st, "dim")
        body.append(line + "\n", style=style)
        if ev:
            body.append(f"  {ev}\n", style="dim")
    title = "Plan" if compact else "Hybrid checklist"
    return Panel(body, title=title, border_style="blue")
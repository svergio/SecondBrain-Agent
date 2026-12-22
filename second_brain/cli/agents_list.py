from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from rich.columns import Columns
from rich.console import Group
from rich.panel import Panel
from rich.text import Text

from ..hybrid_checklist import load_plan
from ..pidlock import _pid_alive
from .machine_data import (
    broker_active_model,
    format_broker_plain,
    format_usage_row,
    load_broker_state,
    load_llm_usage_rows,
    orchestrate_log_tail,
    usage_for_lock,
)
from .plan_view import format_plan_plain, plan_summary_line, render_plan_rich


def _ps_field(pid: int, spec: str) -> str:
    if pid <= 0:
        return ""
    try:
        proc = subprocess.run(
            ["ps", "-o", f"{spec}=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout or "").strip().replace("\n", " ")


def _short_cmd(pid: int, *, width: int = 60) -> str:
    cmd = _ps_field(pid, "args")
    if len(cmd) > width:
        return cmd[: width - 3] + "..."
    return cmd


def scan_locks(vault: Path) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    mdir = vault / "Wiki" / "_machine"
    live: list[tuple[str, int]] = []
    stale: list[tuple[str, int]] = []
    if not mdir.is_dir():
        return live, stale
    for f in sorted(mdir.glob("*.pid")):
        name = f.stem
        try:
            pid = int(f.read_text(encoding="utf-8").strip() or "0")
        except (ValueError, OSError, PermissionError):
            stale.append((name, 0))
            continue
        if pid and _pid_alive(pid):
            live.append((name, pid))
        else:
            stale.append((name, pid))
    return live, stale


def status_log_tail(vault: Path, *, lines: int = 5) -> list[str]:
    path = vault / "Wiki" / "_machine" / "status.log"
    if not path.is_file():
        return []
    try:
        rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return rows[-lines:] if rows else []


def _lock_column(name: str, pid: int, usage_rows: list[dict[str, Any]]) -> Panel:
    etime = _ps_field(pid, "etime") or "?"
    cmd = _short_cmd(pid, width=48)
    title = f"{name} pid={pid} etime={etime}"
    lines = [ln for ln in (format_usage_row(r) for r in usage_for_lock(usage_rows, name)) if ln]
    if cmd:
        lines.append(cmd)
    body = "\n".join(lines) if lines else "(no usage yet)"
    return Panel(body, title=title, border_style="cyan")


def build_agents_live(vault: Path) -> Group:
    live, stale = scan_locks(vault)
    usage_rows = load_llm_usage_rows(vault)
    cols: list[Panel] = []
    for name, pid in live[:4]:
        cols.append(_lock_column(name, pid, usage_rows))
    if len(live) > 4:
        cols.append(Panel(f"+{len(live) - 4} more locks", border_style="dim"))
    if not cols:
        cols.append(Panel("no agents running", border_style="dim"))
    top = Columns(cols, equal=True, expand=True)
    plan = load_plan(vault)
    broker = load_broker_state(vault)
    parts: list[Any] = [top, render_plan_rich(plan, compact=True), Panel(format_broker_plain(broker, compact=True), title="Broker", border_style="magenta")]
    if stale:
        stale_lines = "\n".join(f"{n}\tpid={p}" for n, p in stale)
        parts.append(Panel(stale_lines, title="stale", border_style="red"))
    orch = orchestrate_log_tail(vault)
    if orch:
        parts.append(Panel("\n".join(orch), title="orchestrate_hybrid.log", border_style="dim"))
    wiki_tail = status_log_tail(vault)
    if wiki_tail:
        parts.append(Panel("\n".join(wiki_tail), title="status.log", border_style="dim"))
    return Group(*parts)


def format_agents_report(vault: Path) -> str:
    live, stale = scan_locks(vault)
    plan = load_plan(vault)
    broker = load_broker_state(vault)
    out: list[str] = []
    summary = plan_summary_line(plan)
    if summary:
        out.append(summary)
    out.append(f"broker active_model={broker_active_model(broker)}")
    if live:
        for name, pid in live:
            etime = _ps_field(pid, "etime") or "?"
            cmd = _short_cmd(pid)
            out.append(f"{name}\tpid={pid}\tetime={etime}\t{cmd}")
    else:
        out.append("no agents running")
    if stale:
        out.append("")
        out.append("stale:")
        for name, pid in stale:
            out.append(f"  {name}\tpid={pid}")
    tail = status_log_tail(vault)
    if tail:
        out.append("")
        out.append("status.log (last 5 lines):")
        for ln in tail:
            out.append(f"  {ln}")
    orch = orchestrate_log_tail(vault, lines=5)
    if orch:
        out.append("")
        out.append("orchestrate_hybrid.log (last 5 lines):")
        for ln in orch:
            out.append(f"  {ln}")
    compact_plan = format_plan_plain(plan, compact=True)
    if compact_plan != "no active plan":
        out.append("")
        out.append(compact_plan)
    return "\n".join(out)
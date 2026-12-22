from __future__ import annotations

import subprocess
from pathlib import Path

from ..pidlock import _pid_alive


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
        except ValueError:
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


def format_agents_report(vault: Path) -> str:
    live, stale = scan_locks(vault)
    out: list[str] = []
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
    return "\n".join(out)
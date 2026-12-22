from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_llm_usage_rows(vault: Path) -> list[dict[str, Any]]:
    path = vault / "Raw" / "_machine" / "llm-usage.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _newest_run_id(rows: list[dict[str, Any]]) -> str:
    best_ts = ""
    best_rid = ""
    for r in rows:
        rid = str(r.get("run_id") or "")
        ts = str(r.get("ts") or "")
        if ts >= best_ts:
            best_ts = ts
            best_rid = rid
    return best_rid


def usage_for_lock(rows: list[dict[str, Any]], lock_name: str, *, limit: int = 6) -> list[dict[str, Any]]:
    if not rows:
        return []
    matched = [r for r in rows if str(r.get("command") or "") == lock_name]
    if matched:
        return matched[-limit:]
    rid = _newest_run_id(rows)
    if rid:
        pool = [r for r in rows if str(r.get("run_id") or "") == rid]
        if pool:
            return pool[-limit:]
    return rows[-limit:]


def format_usage_row(row: dict[str, Any]) -> str:
    ts = str(row.get("ts") or "")
    hhmmss = ts[11:19] if len(ts) >= 19 else (ts[:8] if ts else "??:??:??")
    phase = str(row.get("phase") or "-")
    model = str(row.get("model") or "-")
    try:
        tok = int(row.get("total_tokens") or 0)
        wall_ms = float(row.get("wall_ms") or 0)
    except (TypeError, ValueError):
        return f"{hhmmss} {phase} {model} - -"
    wall_s = f"{wall_ms / 1000:.1f}s" if wall_ms else "0.0s"
    return f"{hhmmss} {phase} {model} {tok} {wall_s}"


def load_broker_state(vault: Path) -> dict[str, Any]:
    return _read_json(vault / "Raw" / "_machine" / "model-broker-queue.json")


def broker_active_model(state: dict[str, Any]) -> str:
    val = state.get("active_model")
    if val is None or val == "":
        return "(none)"
    return str(val)


def format_broker_plain(state: dict[str, Any], *, compact: bool = False) -> str:
    active = broker_active_model(state)
    lines = [f"active_model: {active}"]
    queues = state.get("queues") if isinstance(state.get("queues"), dict) else {}
    for model, jobs in sorted(queues.items(), key=lambda x: str(x[0])):
        if not isinstance(jobs, list):
            continue
        pending = [j for j in jobs if isinstance(j, dict)]
        if not pending and compact:
            continue
        stages = [str(j.get("stage") or "?") for j in pending[:3]]
        lines.append(f"  {model}: queue={len(pending)} stages={','.join(stages) if stages else '-'}")
    return "\n".join(lines) if len(lines) > 1 else lines[0]


def orchestrate_log_tail(vault: Path, *, lines: int = 8) -> list[str]:
    path = vault / "Raw" / "_machine" / "orchestrate_hybrid.log"
    if not path.is_file():
        return []
    try:
        rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return rows[-lines:] if rows else []
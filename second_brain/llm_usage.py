"""Durable LLM token usage ledger (survives MainW / process crash)."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_log_path: Path | None = None
_run_id: str = ""
_totals: dict[str, Any] = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
    "calls": 0,
    "by_model": {},
}


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_usage_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "llm-usage.jsonl"


def default_summary_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "llm-usage-summary.json"


def configure_usage_log(vault: Path, *, run_id: str = "") -> Path:
    """Point the process-wide ledger at vault Raw/_machine. Call at hybrid/curate start."""
    global _log_path, _run_id
    path = default_usage_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        _log_path = path
        if run_id:
            _run_id = run_id
        elif not _run_id:
            _run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        from .mainw_forensics import configure_forensics

        configure_forensics(vault, run_id=_run_id)
    except Exception:  # noqa: BLE001
        pass
    return path


def set_run_id(run_id: str) -> None:
    global _run_id
    with _lock:
        _run_id = (run_id or "").strip() or _run_id


def _extract_usage(resp: Any) -> dict[str, int]:
    prompt = completion = total = 0
    um = getattr(resp, "usage_metadata", None) or {}
    if isinstance(um, dict):
        prompt = int(um.get("input_tokens") or um.get("prompt_tokens") or 0)
        completion = int(um.get("output_tokens") or um.get("completion_tokens") or 0)
        total = int(um.get("total_tokens") or 0)
    rm = getattr(resp, "response_metadata", None) or {}
    if isinstance(rm, dict):
        tu = rm.get("token_usage") or rm.get("usage") or {}
        if isinstance(tu, dict):
            prompt = prompt or int(tu.get("prompt_tokens") or tu.get("input_tokens") or 0)
            completion = completion or int(
                tu.get("completion_tokens") or tu.get("output_tokens") or 0
            )
            total = total or int(tu.get("total_tokens") or 0)
        body = rm.get("body") if isinstance(rm.get("body"), dict) else {}
        bu = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        if bu:
            prompt = prompt or int(bu.get("prompt_tokens") or bu.get("input_tokens") or 0)
            completion = completion or int(
                bu.get("completion_tokens") or bu.get("output_tokens") or 0
            )
            total = total or int(bu.get("total_tokens") or 0)
    if not total and (prompt or completion):
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def record_response_usage(
    resp: Any,
    *,
    model: str = "",
    phase: str = "",
    command: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one usage row. Safe no-op if ledger not configured or usage missing."""
    if os.environ.get("SECOND_BRAIN_USAGE_LOG", "1").strip().lower() in {"0", "false", "off", "no"}:
        return None
    path = _log_path
    if path is None:
        return None
    usage = _extract_usage(resp)
    if not usage["total_tokens"] and not usage["prompt_tokens"] and not usage["completion_tokens"]:
        # still record call with zeros so crash forensics sees activity
        pass
    mid = (model or "").strip() or "unknown"
    row: dict[str, Any] = {
        "ts": _utc(),
        "run_id": _run_id,
        "model": mid,
        "phase": phase or "",
        "command": command or "",
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "total_tokens": usage["total_tokens"],
        "wall_ms": None,
    }
    if extra:
        row.update(extra)
    with _lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _totals["prompt_tokens"] += usage["prompt_tokens"]
        _totals["completion_tokens"] += usage["completion_tokens"]
        _totals["total_tokens"] += usage["total_tokens"]
        _totals["calls"] += 1
        by = _totals["by_model"].setdefault(
            mid,
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0},
        )
        by["prompt_tokens"] += usage["prompt_tokens"]
        by["completion_tokens"] += usage["completion_tokens"]
        by["total_tokens"] += usage["total_tokens"]
        by["calls"] += 1
        summary = {
            "updated_at": _utc(),
            "run_id": _run_id,
            "totals": dict(_totals),
            "by_model": {k: dict(v) for k, v in _totals["by_model"].items()},
        }
        # summary next to jsonl when path is under _machine
        summary_path = path.with_name("llm-usage-summary.json")
        tmp = summary_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(summary_path)
    return row


def totals_snapshot() -> dict[str, Any]:
    with _lock:
        return {
            "run_id": _run_id,
            "totals": dict(_totals),
            "by_model": {k: dict(v) for k, v in _totals["by_model"].items()},
            "log_path": str(_log_path) if _log_path else "",
        }

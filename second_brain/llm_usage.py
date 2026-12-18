"""Durable LLM token usage ledger (survives MainW / process crash)."""

from __future__ import annotations

import json
import os
import re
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
    "by_phase": {},
}

_GGUF_ALIAS_HINTS: tuple[tuple[str, str], ...] = (
    ("qwen4-35b-iq2", "qwen4-35b-iq2"),
    ("qwen4-35b-uncensored", "qwen4-35b-uncensored"),
    ("inkling-2-mini-uncensored", "inkling-2-mini-uncensored"),
    ("inkling-2-mini", "inkling-2-mini"),
    ("nemotron-decision", "nemotron-decision"),
    ("openjev-2", "nemotron-decision"),
    ("qwen38-neo-coder", "qwen38-neo-coder-iq2"),
    ("qwen25-vl", "qwen25-vl-7b"),
)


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


def normalize_model_id(model: str) -> str:
    mid = (model or "").strip()
    if not mid:
        return "unknown"
    low = mid.replace("\\", "/").casefold()
    if low.endswith(".gguf") or "/hf-gguf/" in low or "swap-catalog" in low or "\\" in mid:
        # Prefer semantic aliases over raw shard filenames.
        if "qwen4" in low and "uncensored" in low:
            return "qwen4-35b-uncensored"
        if "qwen4" in low and ("iq2" in low or "ud-iq2" in low or "35b" in low):
            return "qwen4-35b-iq2"
        if "inkling" in low and "uncensored" in low:
            return "inkling-2-mini-uncensored"
        if "inkling" in low:
            return "inkling-2-mini"
        if "nemotron" in low or "openjev" in low or low in {"jev", "decision"}:
            return "nemotron-decision"
        if "neo-coder" in low or ("qwen38" in low and "coder" in low):
            return "qwen38-neo-coder-iq2"
        if "qwen25-vl" in low or "qwen2.5-vl" in low:
            return "qwen25-vl-7b"
        for needle, alias in _GGUF_ALIAS_HINTS:
            if needle in low:
                return alias
        stem = Path(mid.replace("\\", "/")).name
        stem = re.sub(r"-000\d+-of-\d+\.gguf$", "", stem, flags=re.I)
        stem = re.sub(r"\.gguf$", "", stem, flags=re.I)
        return stem or "unknown"
    return mid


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


def _bump_bucket(bucket: dict[str, Any], key: str, usage: dict[str, int]) -> None:
    row = bucket.setdefault(
        key,
        {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0},
    )
    row["prompt_tokens"] += usage["prompt_tokens"]
    row["completion_tokens"] += usage["completion_tokens"]
    row["total_tokens"] += usage["total_tokens"]
    row["calls"] += 1


def record_usage_row(
    *,
    model: str = "",
    phase: str = "",
    command: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    wall_ms: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one usage row from raw token counts (forensics / Decisions / tests)."""
    if os.environ.get("SECOND_BRAIN_USAGE_LOG", "1").strip().lower() in {"0", "false", "off", "no"}:
        return None
    path = _log_path
    if path is None:
        return None
    prompt = int(prompt_tokens or 0)
    completion = int(completion_tokens or 0)
    total = int(total_tokens or 0) or (prompt + completion)
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    mid = normalize_model_id(model)
    phase_s = (phase or "").strip() or "unknown"
    row: dict[str, Any] = {
        "ts": _utc(),
        "run_id": _run_id,
        "model": mid,
        "phase": phase_s,
        "command": (command or "").strip(),
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "total_tokens": usage["total_tokens"],
        "wall_ms": wall_ms,
    }
    if extra:
        for k, v in extra.items():
            if k not in row:
                row[k] = v
    with _lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _totals["prompt_tokens"] += usage["prompt_tokens"]
        _totals["completion_tokens"] += usage["completion_tokens"]
        _totals["total_tokens"] += usage["total_tokens"]
        _totals["calls"] += 1
        _bump_bucket(_totals["by_model"], mid, usage)
        _bump_bucket(_totals["by_phase"], phase_s, usage)
        summary = {
            "updated_at": _utc(),
            "run_id": _run_id,
            "totals": {
                "prompt_tokens": _totals["prompt_tokens"],
                "completion_tokens": _totals["completion_tokens"],
                "total_tokens": _totals["total_tokens"],
                "calls": _totals["calls"],
                "by_model": {k: dict(v) for k, v in _totals["by_model"].items()},
                "by_phase": {k: dict(v) for k, v in _totals["by_phase"].items()},
            },
            "by_model": {k: dict(v) for k, v in _totals["by_model"].items()},
            "by_phase": {k: dict(v) for k, v in _totals["by_phase"].items()},
        }
        summary_path = path.with_name("llm-usage-summary.json")
        tmp = summary_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(summary_path)
    return row


def record_response_usage(
    resp: Any,
    *,
    model: str = "",
    phase: str = "",
    command: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one usage row from an AIMessage-like response."""
    usage = _extract_usage(resp)
    mid = (model or "").strip()
    if not mid:
        mid = str((getattr(resp, "response_metadata", None) or {}).get("model_name") or "")
    wall = None
    if extra and extra.get("wall_ms") is not None:
        try:
            wall = int(extra.get("wall_ms"))
        except (TypeError, ValueError):
            wall = None
    extra_clean = {k: v for k, v in (extra or {}).items() if k != "wall_ms"}
    return record_usage_row(
        model=mid,
        phase=phase,
        command=command,
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        total_tokens=usage["total_tokens"],
        wall_ms=wall,
        extra=extra_clean or None,
    )


def totals_snapshot() -> dict[str, Any]:
    with _lock:
        return {
            "run_id": _run_id,
            "totals": {
                "prompt_tokens": _totals["prompt_tokens"],
                "completion_tokens": _totals["completion_tokens"],
                "total_tokens": _totals["total_tokens"],
                "calls": _totals["calls"],
            },
            "by_model": {k: dict(v) for k, v in _totals["by_model"].items()},
            "by_phase": {k: dict(v) for k, v in _totals["by_phase"].items()},
            "log_path": str(_log_path) if _log_path else "",
        }

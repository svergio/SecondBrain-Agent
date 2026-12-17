"""Per-note curation quality ledger (beyond wrote=N)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_lock = threading.Lock()


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_quality_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "curation-quality.jsonl"


def default_summary_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "curation-quality-summary.json"


def append_quality_row(vault: Path, row: dict[str, Any]) -> None:
    path = default_quality_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": _utc(), **row}
    with _lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        _refresh_summary(path)


def _refresh_summary(jsonl_path: Path) -> None:
    lines = jsonl_path.read_text(encoding="utf-8").splitlines() if jsonl_path.is_file() else []
    rows: list[dict[str, Any]] = []
    for line in lines[-500:]:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    wrote = [r for r in rows if r.get("ok")]
    failed = [r for r in rows if r.get("ok") is False]
    sources = sum(int(r.get("sources_n") or 0) for r in wrote)
    deleted = sum(int(r.get("deleted_raw") or 0) for r in wrote)
    verify_fail = sum(1 for r in failed if r.get("problems"))
    repaired = sum(1 for r in wrote if r.get("repaired"))
    summary = {
        "updated_at": _utc(),
        "rows_sample": len(rows),
        "wrote": len(wrote),
        "failed": len(failed),
        "sources_merged": sources,
        "deleted_raw": deleted,
        "verify_fail": verify_fail,
        "repaired": repaired,
    }
    out = jsonl_path.with_name("curation-quality-summary.json")
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out)

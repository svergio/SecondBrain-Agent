#!/usr/bin/env python3
"""Audit one curate-raw / hybrid run: placeholder notes, Raw deletes vs snapshots, research digests.

Exit code 0 when every check passes, 1 otherwise. Prints a JSON report.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from second_brain.thought_schema import agent_status_hits, placeholder_count  # noqa: E402

MACHINE = Path("Raw") / "_machine"
SKIP_TOP = {"Raw", "Wiki", "Экспорты чатов", "Важно"}


def _parse_since(raw: str) -> dt.datetime:
    text = raw.strip()
    if re.fullmatch(r"\d{8}T\d{6}Z?", text):
        return dt.datetime.strptime(text[:15], "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc)
    text = text.replace("Z", "+00:00")
    when = dt.datetime.fromisoformat(text)
    return when if when.tzinfo else when.astimezone()


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _log_line_time(line: str) -> dt.datetime | None:
    match = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    if not match:
        return None
    naive = dt.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    return naive.astimezone()


def _row_time(row: dict) -> dt.datetime | None:
    raw = str(row.get("ts") or "")
    if not raw:
        return None
    try:
        return _parse_since(raw)
    except ValueError:
        return None


def audit(vault: Path, since: dt.datetime, log: Path | None) -> dict:
    notes = []
    for path in vault.rglob("*.md"):
        rel = path.relative_to(vault)
        if rel.parts[0] in SKIP_TOP or rel.name.startswith("_"):
            continue
        mtime = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc)
        if mtime < since:
            continue
        body = path.read_text(encoding="utf-8", errors="replace")
        notes.append(
            {
                "rel": str(rel),
                "placeholders": placeholder_count(body),
                "status_report": agent_status_hits(body),
            }
        )
    bad_notes = [n for n in notes if n["placeholders"] or n["status_report"]]

    quality = [r for r in _jsonl(vault / MACHINE / "curation-quality.jsonl") if (_row_time(r) or since) >= since]
    verified_deletes = sum(int(r.get("deleted_raw") or 0) for r in quality if r.get("ok"))

    snapshots = []
    rev_dir = vault / MACHINE / "revisions"
    for meta in rev_dir.glob("*.json") if rev_dir.is_dir() else []:
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        when = _row_time(data)
        if when and when >= since and data.get("op") == "delete" and str(data.get("rel", "")).startswith("Raw/"):
            snapshots.append(data)
    source_snapshots = [s for s in snapshots if s.get("command") == "delete_raw_source"]

    usage = [r for r in _jsonl(vault / MACHINE / "llm-usage.jsonl") if (_row_time(r) or since) >= since]
    research_wall = sum(int(r.get("wall_ms") or 0) for r in usage if r.get("phase") == "curate-research") / 1000

    digests: list[int] = []
    findings: list[int] = []
    if log and log.is_file():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            when = _log_line_time(line)
            if when is not None and when < since:
                continue
            digest_hit = re.search(r"\[curate-research\].*?digest_chars=(\d+)", line)
            if digest_hit:
                digests.append(int(digest_hit.group(1)))
            findings_hit = re.search(r"\[curate-decide\].*?findings_chars=(\d+)", line)
            if findings_hit:
                findings.append(int(findings_hit.group(1)))

    checks = {
        "no_placeholder_notes": not bad_notes,
        "raw_deletes_match_verified_sources": len(source_snapshots) == verified_deletes,
    }
    if log:
        checks["research_digest_nonempty"] = bool(digests) and all(d > 0 for d in digests)
        checks["decide_has_findings"] = bool(findings) and all(f > 0 for f in findings)
    return {
        "since": since.isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
        "notes_touched": len(notes),
        "bad_notes": bad_notes,
        "quality_rows": len(quality),
        "quality_ok": sum(1 for r in quality if r.get("ok")),
        "verified_source_deletes": verified_deletes,
        "raw_delete_snapshots": len(snapshots),
        "raw_source_snapshots": len(source_snapshots),
        "research_wall_sec": round(research_wall),
        "digest_chars": digests,
        "findings_chars": findings,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vault", required=True, type=Path)
    ap.add_argument("--since", required=True, help="ISO time or YYYYMMDDTHHMMSS (UTC) of run start")
    ap.add_argument("--log", type=Path, default=None, help="hybrid/curate log to read digest/findings sizes")
    args = ap.parse_args()
    report = audit(args.vault, _parse_since(args.since), args.log)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

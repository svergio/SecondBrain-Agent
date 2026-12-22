"""Graph health: orphans, stubs, broken wikilinks. No auto-delete."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..gpu_lock import acquire_gpu
from ..obsidian_format import parse_wikilink

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
STUB_CHARS = 280


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def state_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "graph-lint-state.json"


def _iter_md(vault: Path) -> list[Path]:
    skip_prefix = ("Важно/", "Экспорты")
    out: list[Path] = []
    for path in vault.rglob("*.md"):
        if not path.is_file():
            continue
        rel = path.relative_to(vault).as_posix()
        if any(rel.startswith(p) for p in skip_prefix):
            continue
        if "/_machine/" in f"/{rel}/":
            continue
        out.append(path)
    return out


def _resolve_link(vault: Path, link: str, from_rel: str) -> str | None:
    target, _alias, _heading = parse_wikilink(link)
    link = (target or link).strip().replace("\\", "/")
    candidates = [
        link if link.endswith(".md") else f"{link}.md",
        link,
    ]
    # relative to source dir
    base = (vault / from_rel).parent
    for c in candidates:
        p = vault / c
        if p.is_file():
            return p.relative_to(vault).as_posix()
        p2 = (base / c).resolve()
        try:
            if p2.is_file() and vault in p2.parents or p2.parent == vault:
                return p2.relative_to(vault).as_posix()
        except Exception:  # noqa: BLE001
            pass
    # basename search (cheap): exact stem match under vault limited
    stem = Path(link).name
    hits = list(vault.rglob(stem if stem.endswith(".md") else f"{stem}.md"))
    hits = [h for h in hits if "/_machine/" not in h.as_posix() and "Важно/" not in h.as_posix()]
    if len(hits) == 1:
        return hits[0].relative_to(vault).as_posix()
    return None


def _run_graph_lint_unlocked(
    vault: Path,
    *,
    max_report: int = 80,
    enqueue: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    files = _iter_md(vault)
    incoming: dict[str, int] = {p.relative_to(vault).as_posix(): 0 for p in files}
    broken: list[dict[str, str]] = []
    stubs: list[str] = []
    for path in files:
        rel = path.relative_to(vault).as_posix()
        body = path.read_text(encoding="utf-8", errors="replace")
        if len(body.strip()) < STUB_CHARS and not rel.endswith("/_HOME.md"):
            stubs.append(rel)
        for m in WIKILINK_RE.finditer(body):
            target = _resolve_link(vault, m.group(1), rel)
            if target is None:
                broken.append({"from": rel, "link": m.group(1)})
            else:
                incoming[target] = incoming.get(target, 0) + 1
    orphans = [
        rel
        for rel, n in incoming.items()
        if n == 0 and not rel.endswith("/_HOME.md") and not Path(rel).name.startswith("_")
    ]
    report = {
        "ok": True,
        "scanned": len(files),
        "orphans": orphans[:max_report],
        "orphan_count": len(orphans),
        "stubs": stubs[:max_report],
        "stub_count": len(stubs),
        "broken": broken[:max_report],
        "broken_count": len(broken),
        "updated_at": now_utc(),
    }
    if persist:
        path = state_path(vault)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_path = vault / "Wiki" / "_machine" / "graph-lint-last.md"
        lines = [
            f"# Graph lint {now_utc()}",
            "",
            f"scanned={report['scanned']} orphans={report['orphan_count']} "
            f"stubs={report['stub_count']} broken={report['broken_count']}",
            "",
            "## Orphans (sample)",
        ]
        for o in report["orphans"][:30]:
            lines.append(f"- `{o}`")
        lines.append("\n## Stubs (sample)")
        for s in report["stubs"][:30]:
            lines.append(f"- `{s}`")
        lines.append("\n## Broken (sample)")
        for b in report["broken"][:30]:
            lines.append(f"- `{b['from']}` → `{b['link']}`")
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        if enqueue:
            qpath = vault / "Promotion" / "_queue.md"
            if qpath.exists():
                chunk = (
                    f"\n## {now_utc()[:10]} — graph-lint\n"
                    f"- orphans: {report['orphan_count']}\n"
                    f"- stubs: {report['stub_count']}\n"
                    f"- broken: {report['broken_count']}\n"
                    f"- report: `Wiki/_machine/graph-lint-last.md`\n"
                    f"- status: queued\n"
                )
                body = qpath.read_text(encoding="utf-8", errors="replace")
                if "## Open" in body:
                    body = body.replace("## Open\n", "## Open\n" + chunk + "\n", 1)
                else:
                    body += chunk
                qpath.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")

    logging.info(
        "graph-lint scanned=%s orphans=%s stubs=%s broken=%s",
        report["scanned"],
        report["orphan_count"],
        report["stub_count"],
        report["broken_count"],
    )
    return report


def run_graph_lint(
    vault: Path,
    *,
    max_report: int = 80,
    enqueue: bool = False,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "graph-lint")
    try:
        return _run_graph_lint_unlocked(vault, max_report=max_report, enqueue=enqueue)
    finally:
        lock.release()

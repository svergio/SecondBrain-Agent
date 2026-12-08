"""Contradiction scan + queued refactor apply (no mass delete)."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..gpu_lock import acquire_gpu
from ..safety import assert_obsidian_writable
from ..tools import tool_obsidian_put

FAMILY_ROOTS = (
    "Ideas",
    "Creative",
    "Startups",
    "AI",
    "Work-Dev",
    "Pet-Projects",
    "Homelab",
    "Roleplay",
    "Life",
    "Entertainment",
    "Wiki",
    "Promotion",
)

TITLE_RE = re.compile(r"^#\s+(.+)$", re.M)


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def queue_path(vault: Path) -> Path:
    return vault / "Promotion" / "_queue.md"


def reviews_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "reviews"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _iter_knowledge_md(vault: Path) -> list[Path]:
    out: list[Path] = []
    for root_name in FAMILY_ROOTS:
        root = vault / root_name
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            if not path.is_file():
                continue
            rel = path.relative_to(vault).as_posix()
            if "/_machine/" in f"/{rel}/" or path.name.startswith("_"):
                continue
            if rel.startswith("Важно/") or "Экспорты" in rel:
                continue
            out.append(path)
    return out


def _norm_title(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def run_contradict_scan(vault: Path, *, max_pairs: int = 40) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        by_title: dict[str, list[str]] = defaultdict(list)
        for path in _iter_knowledge_md(vault):
            rel = path.relative_to(vault).as_posix()
            body = path.read_text(encoding="utf-8", errors="replace")
            m = TITLE_RE.search(body)
            title = _norm_title(m.group(1) if m else path.stem)
            if len(title) < 3:
                continue
            by_title[title].append(rel)
        pairs: list[dict[str, Any]] = []
        for title, paths in sorted(by_title.items(), key=lambda kv: -len(kv[1])):
            if len(paths) < 2:
                continue
            pairs.append({"title": title, "paths": paths[:8], "kind": "duplicate_title"})
            if len(pairs) >= max_pairs:
                break
        report_name = f"contradict-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.md"
        report_rel_fs = reviews_dir(vault) / report_name
        lines = [
            f"# Contradiction scan {now_utc()}",
            "",
            f"Pairs: {len(pairs)}",
            "",
        ]
        for p in pairs:
            lines.append(f"## {p['title']}")
            for path in p["paths"]:
                lines.append(f"- `{path}`")
            lines.append("")
        report_rel_fs.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Append open queue bullets (filesystem + obsidian if Promotion exists)
        queue_rel = "Promotion/_queue.md"
        bullets = []
        for p in pairs[:15]:
            bullets.append(
                f"## {now_utc()[:10]} — contradict — {p['title']}\n"
                f"- source: `{p['paths'][0]}`\n"
                f"- peers: {', '.join(f'`{x}`' for x in p['paths'][1:])}\n"
                f"- reason: duplicate_title\n"
                f"- status: queued\n"
            )
        if bullets:
            qpath = vault / queue_rel
            if qpath.exists():
                body = qpath.read_text(encoding="utf-8", errors="replace")
                if "## Open" in body:
                    body = body.replace("## Open\n", "## Open\n\n" + "\n".join(bullets) + "\n", 1)
                else:
                    body = body.rstrip() + "\n\n## Open\n\n" + "\n".join(bullets) + "\n"
                try:
                    assert_obsidian_writable(queue_rel)
                    tool_obsidian_put(queue_rel, body if body.endswith("\n") else body + "\n")
                except Exception as exc:  # noqa: BLE001
                    logging.warning("queue obsidian put failed, writing fs: %s", exc)
                    qpath.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")

        logging.info("contradict-scan pairs=%s report=%s", len(pairs), report_rel_fs)
        return {
            "ok": True,
            "pairs": len(pairs),
            "report": str(report_rel_fs.relative_to(vault)),
            "sample": pairs[:5],
        }
    finally:
        lock.release()


def run_refactor_apply(vault: Path, rel: str, *, keep: str = "") -> dict[str, Any]:
    """Merge duplicate note into keep path: append stub pointer; do not delete source."""
    lock = acquire_gpu(vault, "maintain")
    try:
        rel = rel.replace("\\", "/").lstrip("/")
        assert_obsidian_writable(rel)
        if rel.startswith("Важно/") or rel.startswith("Экспорты"):
            raise PermissionError("refactor forbidden for Важно/exports")
        src = vault / rel
        if not src.is_file():
            raise FileNotFoundError(rel)
        keep_rel = (keep or "").replace("\\", "/").lstrip("/")
        if not keep_rel:
            # pick first peer from queue mention or fail
            raise ValueError("refactor-apply requires --keep path of canonical note")
        assert_obsidian_writable(keep_rel)
        keep_path = vault / keep_rel
        if not keep_path.is_file():
            raise FileNotFoundError(keep_rel)
        src_body = src.read_text(encoding="utf-8", errors="replace")
        keep_body = keep_path.read_text(encoding="utf-8", errors="replace")
        pointer = f"\n\n## Refactor note\n\nCanonical: [[{keep_rel.replace('.md', '')}]]\n"
        if "Canonical:" not in src_body:
            new_src = src_body.rstrip() + pointer + "\n"
            tool_obsidian_put(rel, new_src)
        back = f"\n- Merged peer: [[{rel.replace('.md', '')}]]\n"
        if rel not in keep_body:
            # append under sources-ish
            tool_obsidian_put(keep_rel, keep_body.rstrip() + "\n\n## Related duplicates\n" + back + "\n")
        logging.info("refactor-apply %s -> keep %s", rel, keep_rel)
        return {"ok": True, "rel": rel, "keep": keep_rel, "deleted": False}
    finally:
        lock.release()

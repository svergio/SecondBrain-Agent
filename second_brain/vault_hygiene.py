from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

_SKIP_TOP = frozenset({"Raw", "Важно", "Экспорты чатов"})
_SKIP_PARTS = frozenset({".obsidian", ".trash", "_machine"})


def _is_blank_md(path: Path) -> bool:
    try:
        size = path.stat().st_size
        if size == 0:
            return True
        if size <= 16:
            return not path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    return False


def find_empty_stubs(vault: Path) -> list[Path]:
    """0-byte notes: Obsidian materializes unresolved [[wikilinks]] as empty files."""
    found: list[Path] = []
    for path in vault.rglob("*.md"):
        rel = path.relative_to(vault)
        parts = rel.parts
        if parts[0] in _SKIP_TOP or parts[0].startswith("."):
            continue
        if any(p in _SKIP_PARTS for p in parts):
            continue
        if path.name.startswith("_"):
            continue
        if _is_blank_md(path):
            found.append(path)
    return found


def sweep_empty_stubs(vault: Path, *, apply: bool) -> dict[str, Any]:
    stubs = find_empty_stubs(vault)
    rels = [p.relative_to(vault).as_posix() for p in stubs]
    removed: list[str] = []
    if apply:
        for path, rel in zip(stubs, rels):
            try:
                path.unlink()
                removed.append(rel)
            except OSError as exc:
                logging.warning("empty stub unlink failed %s: %s", rel, exc)
    if rels:
        logging.info("empty obsidian stubs apply=%s found=%s removed=%s", apply, len(rels), len(removed))
    return {"found": rels, "removed": removed}

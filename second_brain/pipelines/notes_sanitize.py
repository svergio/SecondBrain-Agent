from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from ..obsidian_format import sanitize_obsidian_note
from ..tools import tool_obsidian_put

DEFAULT_FAMILY_PREFIXES = ("Work-Dev/", "Startups/", "Homelab/", "AI/", "AI-Lab/")


def _iter_notes(vault: Path, prefixes: list[str]) -> list[Path]:
    out: list[Path] = []
    for pref in prefixes:
        root = vault / pref.rstrip("/")
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            if not path.is_file():
                continue
            rel = path.relative_to(vault).as_posix()
            if path.name.startswith("_"):
                continue
            if "/_machine/" in f"/{rel}/":
                continue
            out.append(path)
    return sorted(out)


def run_notes_sanitize(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    prefs = [p if p.endswith("/") else f"{p}/" for p in (prefixes or list(DEFAULT_FAMILY_PREFIXES))]
    vault_s = str(vault.resolve())
    changed: list[dict[str, Any]] = []
    scanned = 0
    for path in _iter_notes(vault, prefs):
        scanned += 1
        rel = path.relative_to(vault).as_posix()
        original = path.read_text(encoding="utf-8", errors="replace")
        cleaned = sanitize_obsidian_note(original, note_rel=rel, vault_root=vault_s)
        if cleaned == original:
            continue
        entry = {"rel": rel, "chars_before": len(original), "chars_after": len(cleaned)}
        if apply:
            prev = os.environ.get("SECOND_BRAIN_VAULT")
            os.environ["SECOND_BRAIN_VAULT"] = str(vault)
            try:
                tool_obsidian_put(rel, cleaned if cleaned.endswith("\n") else cleaned + "\n")
            finally:
                if prev is not None:
                    os.environ["SECOND_BRAIN_VAULT"] = prev
                else:
                    os.environ.pop("SECOND_BRAIN_VAULT", None)
            entry["wrote"] = True
        else:
            entry["wrote"] = False
        changed.append(entry)
        logging.info("notes-sanitize %s delta=%s", rel, entry["chars_after"] - entry["chars_before"])
    return {
        "ok": True,
        "scanned": scanned,
        "changed": len(changed),
        "apply": apply,
        "items": changed,
    }

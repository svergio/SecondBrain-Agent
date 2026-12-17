"""Obsidian vault hygiene / admin reset.

Wipes generated second-brain content. NEVER copies test data
(Экспорты чатов / скрины). For test data use:
  scripts/raw_refill_from_exports.sh
  scripts/raw_sync_screens.sh
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path
from typing import Any

from ..obsidian_format import write_vault_bases_and_canvas
from ..safety import is_protected_vault_rel

KEEP_TOP_DIRS = frozenset({"Важно", "Raw", "Wiki", "Promotion", ".obsidian"})

GENERATED_FAMILY_DIRS = (
    "AI",
    "AI-Lab",
    "Analytics",
    "Companies",
    "Job",
    "Homelab",
    "Work-Dev",
    "Startups",
    "Pet-Projects",
    "Creative",
    "Entertainment",
    "Life",
    "Ideas",
    "Screen",
    "Roleplay",
    "Data-Engineering",
    "CEC Лиды и проекты",
    "Ideals",
    "Project",
    "Referens_projects",
    "Research",
    "PcPartPicerRu",
)

WIKI_GENERATED_SUBDIRS = ("Concepts", "Technologies", "Terms", "Entities", "_INVENTORY", "_drafts")

# Keep screenshot/vlm dirs. `log` is rebuilt empty (archive wiped, current cleared).
RAW_MACHINE_KEEP = frozenset({"скрины", "vlm-inbox", "vlm-done", "vlm-noise", "log"})


def _sha_file_list(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda x: x.as_posix()):
        h.update(p.as_posix().encode("utf-8"))
        try:
            h.update(str(p.stat().st_mtime_ns).encode("utf-8"))
            h.update(str(p.stat().st_size).encode("utf-8"))
        except OSError:
            h.update(b"missing")
    return h.hexdigest()


def snapshot_vazhno(vault: Path) -> dict[str, Any]:
    root = vault / "Важно"
    files: list[Path] = []
    if root.is_dir():
        files = [p for p in root.rglob("*") if p.is_file()]
    return {
        "count": len(files),
        "sha": _sha_file_list(files),
        "files": [p.relative_to(vault).as_posix() for p in sorted(files, key=lambda x: x.as_posix())],
    }


def _rm_tree_contents(path: Path, *, keep_names: frozenset[str] | None = None) -> list[str]:
    removed: list[str] = []
    if not path.is_dir():
        return removed
    keep = keep_names or frozenset()
    for child in list(path.iterdir()):
        if child.name in keep or child.name.startswith("."):
            continue
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.as_posix())
        elif child.is_file():
            child.unlink(missing_ok=True)
            removed.append(child.as_posix())
    return removed


def run_vault_reset(vault: Path, *, dry_run: bool = True) -> dict[str, Any]:
    """Admin hygiene only. Does not touch Важно, Raw/скрины contents, or any export sources."""
    before = snapshot_vazhno(vault)

    plan_remove_dirs: list[str] = []
    plan_remove_files: list[str] = []
    plan_clear_contents: list[str] = []

    for name in GENERATED_FAMILY_DIRS:
        d = vault / name
        if d.is_dir():
            plan_remove_dirs.append(d.as_posix())

    if vault.is_dir():
        for child in vault.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name in KEEP_TOP_DIRS or child.name in GENERATED_FAMILY_DIRS:
                continue
            if is_protected_vault_rel(child.name):
                continue
            plan_remove_dirs.append(child.as_posix())

    if vault.is_dir():
        for child in vault.iterdir():
            if child.name.startswith("."):
                continue
            if child.is_file() and child.suffix.lower() in {".md", ".canvas"}:
                rel = child.relative_to(vault).as_posix()
                if is_protected_vault_rel(rel):
                    continue
                plan_remove_files.append(child.as_posix())

    wiki = vault / "Wiki"
    for sub in WIKI_GENERATED_SUBDIRS:
        d = wiki / sub
        if d.is_dir():
            plan_remove_dirs.append(d.as_posix())
    if wiki.is_dir():
        for child in wiki.iterdir():
            if child.name.startswith("_") and child.is_file():
                plan_remove_files.append(child.as_posix())
            elif child.is_file() and child.suffix.lower() in {".md", ".canvas", ".base"}:
                plan_remove_files.append(child.as_posix())

    promo = vault / "Promotion"
    if promo.is_dir():
        plan_clear_contents.append(promo.as_posix())

    raw = vault / "Raw"
    if raw.is_dir():
        for child in list(raw.iterdir()):
            if child.name.startswith(".") or child.name == "скрины" or child.name == "_machine":
                continue
            if child.is_dir():
                plan_remove_dirs.append(child.as_posix())
            elif child.is_file():
                plan_remove_files.append(child.as_posix())
        for p in raw.rglob("*.md"):
            if not p.is_file():
                continue
            rel = p.relative_to(vault).as_posix()
            if rel.startswith("Raw/скрины/") or "/_machine/" in f"/{rel}/":
                continue
            if is_protected_vault_rel(rel):
                continue
            if p.as_posix() not in plan_remove_files:
                plan_remove_files.append(p.as_posix())

    for machine in (vault / "Raw" / "_machine", vault / "Wiki" / "_machine"):
        if machine.is_dir():
            for child in machine.iterdir():
                if child.name in RAW_MACHINE_KEEP or child.name.startswith("."):
                    continue
                if child.is_file():
                    plan_remove_files.append(child.as_posix())
                elif child.is_dir():
                    plan_remove_dirs.append(child.as_posix())

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "vazhno_before": {"count": before["count"], "sha": before["sha"]},
            "would_remove_dirs": plan_remove_dirs,
            "would_remove_files_count": len(plan_remove_files),
            "would_clear_contents": plan_clear_contents,
            "note": "admin hygiene only — test data: raw_refill_from_exports.sh / raw_sync_screens.sh",
        }

    removed_dirs: list[str] = []
    removed_files: list[str] = []

    for dpath in plan_remove_dirs:
        d = Path(dpath)
        if not d.is_dir():
            continue
        try:
            rel = d.relative_to(vault).as_posix()
        except ValueError:
            continue
        if is_protected_vault_rel(rel) or rel == "Важно" or rel.startswith("Важно/"):
            continue
        if rel.startswith("Raw/скрины"):
            continue
        shutil.rmtree(d, ignore_errors=True)
        removed_dirs.append(rel)

    for fpath in plan_remove_files:
        p = Path(fpath)
        if not p.exists():
            continue
        try:
            rel = p.relative_to(vault).as_posix()
        except ValueError:
            continue
        if is_protected_vault_rel(rel) or rel.startswith("Raw/скрины/"):
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed_dirs.append(rel)
        else:
            p.unlink(missing_ok=True)
            removed_files.append(rel)

    for cpath in plan_clear_contents:
        cleared = _rm_tree_contents(Path(cpath))
        removed_files.extend(cleared)

    machine = vault / "Raw" / "_machine"
    if machine.is_dir():
        for child in list(machine.iterdir()):
            if child.name in RAW_MACHINE_KEEP or child.name.startswith("."):
                continue
            if child.is_file():
                child.unlink(missing_ok=True)
                removed_files.append(child.relative_to(vault).as_posix())
            elif child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
                removed_dirs.append(child.relative_to(vault).as_posix())
        for keep_name in ("vlm-inbox", "vlm-done", "vlm-noise"):
            d = machine / keep_name
            d.mkdir(parents=True, exist_ok=True)
            _rm_tree_contents(d)

        # Fresh log tree for clean pipeline tests (admin hygiene, not test-data).
        log_root = machine / "log"
        log_root.mkdir(parents=True, exist_ok=True)
        for sub in ("archive", "current"):
            d = log_root / sub
            d.mkdir(parents=True, exist_ok=True)
            cleared = _rm_tree_contents(d)
            removed_files.extend(cleared)
        (log_root / "current" / "pipeline.log").write_text("", encoding="utf-8")

    wiki_machine = vault / "Wiki" / "_machine"
    if wiki_machine.is_dir():
        for child in list(wiki_machine.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_file() and (child.suffix in {".json", ".jsonl"} or child.name.endswith(".pid")):
                child.unlink(missing_ok=True)
                removed_files.append(child.relative_to(vault).as_posix())
            elif child.is_dir() and child.name == "log":
                cleared = _rm_tree_contents(child)
                removed_files.extend(cleared)

    # Keep structural roots only. Do NOT invent empty family folders —
    # curate/intake create AI/Homelab/... when they actually write notes.
    (vault / "Raw").mkdir(parents=True, exist_ok=True)
    (vault / "Raw" / "скрины").mkdir(parents=True, exist_ok=True)
    (vault / "Promotion").mkdir(parents=True, exist_ok=True)
    (vault / "Wiki").mkdir(parents=True, exist_ok=True)

    bases = write_vault_bases_and_canvas(vault, [])

    after = snapshot_vazhno(vault)
    protected_ok = before["sha"] == after["sha"] and before["count"] == after["count"]
    if not protected_ok:
        logging.error("vault-reset CRITICAL: Важно changed")

    return {
        "ok": protected_ok,
        "dry_run": False,
        "vazhno_before": {"count": before["count"], "sha": before["sha"]},
        "vazhno_after": {"count": after["count"], "sha": after["sha"]},
        "vazhno_unchanged": protected_ok,
        "removed_dirs": removed_dirs,
        "removed_files_count": len(removed_files),
        "bases_canvas": bases,
        "raw_md_count": sum(1 for p in (vault / "Raw").glob("*.md") if p.is_file()),
        "note": "admin hygiene only — test data: raw_refill_from_exports.sh / raw_sync_screens.sh",
    }

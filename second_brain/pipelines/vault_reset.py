"""Safe Second Brain reset: keep Важно + screenshots, wipe generated notes, restore Raw from exports."""

from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path
from typing import Any

from ..obsidian_format import write_vault_bases_and_canvas
from ..safety import is_protected_vault_rel

KEEP_FAMILY_DIRS = frozenset({"Важно", "Raw", "Wiki", "Promotion", ".obsidian"})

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
)

WIKI_GENERATED_SUBDIRS = ("Concepts", "Technologies", "Terms", "Entities")

SMOKE_NAME_MARKERS = (
    "ce-test",
    "ce_test",
    "reply_ok",
    "reply-ok",
    "ping_runlist",
    "ping-runlist",
    "smoke_copilot",
    "smoke-copilot",
    "simple_acknowledgment",
    "simple-acknowledgment",
    "cdt_probe",
    "cdt-probe",
)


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


def _is_smoke_export(name: str) -> bool:
    low = name.lower()
    return any(m in low for m in SMOKE_NAME_MARKERS)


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


def run_vault_reset(
    vault: Path,
    *,
    dry_run: bool = True,
    restore_exports: bool = True,
    max_exports: int = 0,
) -> dict[str, Any]:
    """Reset generated Second Brain content while protecting Важно and Raw/скрины."""
    before = snapshot_vazhno(vault)
    plan_remove_dirs: list[str] = []
    plan_remove_files: list[str] = []
    plan_restore: list[str] = []

    for name in GENERATED_FAMILY_DIRS:
        d = vault / name
        if d.is_dir():
            plan_remove_dirs.append(d.as_posix())

    wiki = vault / "Wiki"
    for sub in WIKI_GENERATED_SUBDIRS:
        d = wiki / sub
        if d.is_dir():
            plan_remove_dirs.append(d.as_posix())

    for machine in (vault / "Raw" / "_machine", vault / "Wiki" / "_machine"):
        if machine.is_dir():
            for child in machine.iterdir():
                if child.name in {"скрины", "vlm-inbox", "vlm-done", "vlm-noise", "log"}:
                    continue
                plan_remove_files.append(child.as_posix())

    # Flat / nested Raw markdown except screenshots and _machine
    raw = vault / "Raw"
    if raw.is_dir():
        for p in raw.rglob("*.md"):
            if not p.is_file():
                continue
            rel = p.relative_to(vault).as_posix()
            if "/_machine/" in f"/{rel}/" or rel.startswith("Raw/скрины/"):
                continue
            if is_protected_vault_rel(rel):
                continue
            plan_remove_files.append(p.as_posix())

    exports_root = vault.parent / "Экспорты чатов"
    restore_candidates: list[Path] = []
    if restore_exports and exports_root.is_dir():
        restore_candidates = sorted(
            p for p in exports_root.glob("*.md") if p.is_file() and not _is_smoke_export(p.name)
        )
        if max_exports > 0:
            restore_candidates = restore_candidates[:max_exports]
        plan_restore = [p.name for p in restore_candidates]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "vazhno_before": before,
            "would_remove_dirs": plan_remove_dirs,
            "would_remove_files_count": len(plan_remove_files),
            "would_restore_exports": len(plan_restore),
            "restore_sample": plan_restore[:20],
        }

    removed_dirs: list[str] = []
    removed_files: list[str] = []
    for dpath in plan_remove_dirs:
        d = Path(dpath)
        if d.is_dir() and not is_protected_vault_rel(d.relative_to(vault).as_posix()):
            shutil.rmtree(d, ignore_errors=True)
            removed_dirs.append(d.relative_to(vault).as_posix())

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
        p.unlink(missing_ok=True)
        removed_files.append(rel)

    # Wipe Raw/_machine state JSON but keep screenshot dirs and logs
    machine = vault / "Raw" / "_machine"
    if machine.is_dir():
        for child in list(machine.iterdir()):
            if child.name in {"скрины", "vlm-inbox", "vlm-done", "vlm-noise", "log"}:
                continue
            if child.is_file():
                child.unlink(missing_ok=True)
                removed_files.append(child.relative_to(vault).as_posix())
            elif child.is_dir() and child.name.startswith("distilled"):
                shutil.rmtree(child, ignore_errors=True)
                removed_dirs.append(child.relative_to(vault).as_posix())

    wiki_machine = vault / "Wiki" / "_machine"
    if wiki_machine.is_dir():
        for child in list(wiki_machine.iterdir()):
            if child.suffix in {".json", ".jsonl"} or child.name.endswith(".pid"):
                child.unlink(missing_ok=True)
                removed_files.append(child.relative_to(vault).as_posix())

    restored = 0
    raw.mkdir(parents=True, exist_ok=True)
    for src in restore_candidates:
        dest = raw / src.name
        if dest.exists():
            continue
        try:
            shutil.copy2(src, dest)
            restored += 1
        except OSError as exc:
            logging.warning("vault-reset restore skip %s: %s", src.name, exc)

    families_for_canvas = [n for n in GENERATED_FAMILY_DIRS if (vault / n).exists() or n in ("Ideas", "AI", "Homelab")]
    # recreate empty family stubs for hubs
    for name in ("Ideas", "AI", "Homelab", "Startups", "Work-Dev", "Pet-Projects"):
        (vault / name).mkdir(parents=True, exist_ok=True)
    bases = write_vault_bases_and_canvas(vault, families_for_canvas or list(GENERATED_FAMILY_DIRS[:8]))

    after = snapshot_vazhno(vault)
    protected_ok = before["sha"] == after["sha"] and before["count"] == after["count"]
    return {
        "ok": protected_ok,
        "dry_run": False,
        "vazhno_before": {"count": before["count"], "sha": before["sha"]},
        "vazhno_after": {"count": after["count"], "sha": after["sha"]},
        "vazhno_unchanged": protected_ok,
        "removed_dirs": removed_dirs,
        "removed_files_count": len(removed_files),
        "restored_exports": restored,
        "bases_canvas": bases,
    }

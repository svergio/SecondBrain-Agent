"""Test-data loaders for Raw/. NOT vault administration.

Separate from vault_reset (hygiene). Sources:
  - Экспорты чатов (excl. cursor/)
  - <vault parent>/скрины → Raw/скрины
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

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


def snapshot_cursor_exports(exports_root: Path) -> dict[str, Any]:
    cursor = exports_root / "cursor"
    files: list[Path] = []
    if cursor.is_dir():
        files = [p for p in cursor.rglob("*") if p.is_file()]
    return {"count": len(files), "sha": _sha_file_list(files)}


def _is_smoke_export(name: str) -> bool:
    low = name.lower()
    return any(m in low for m in SMOKE_NAME_MARKERS)


def find_screens_source(vault: Path) -> Path | None:
    parent = vault.parent
    preferred: list[Path] = []
    for child in parent.iterdir():
        if not child.is_dir():
            continue
        if child.name.strip().replace("\xa0", "") == "скрины":
            preferred.append(child)
    if preferred:
        preferred.sort(
            key=lambda p: sum(1 for x in p.iterdir() if x.is_file() and x.suffix.lower() in IMAGE_EXTS),
            reverse=True,
        )
        return preferred[0]
    desk = Path.home() / "Desktop" / "скрины"
    if desk.is_dir():
        return desk
    return None


def collect_export_sources(exports_root: Path) -> list[tuple[Path, str]]:
    """(src_path, platform_hint). Never reads cursor/."""
    out: list[tuple[Path, str]] = []
    if not exports_root.is_dir():
        return out

    for p in sorted(exports_root.glob("*.md")):
        if not p.is_file() or _is_smoke_export(p.name):
            continue
        out.append((p, "root"))

    for child in sorted(exports_root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name == "cursor":
            continue
        platform = child.name
        for p in sorted(child.rglob("*.md")):
            if not p.is_file() or _is_smoke_export(p.name):
                continue
            try:
                rel = p.relative_to(exports_root).as_posix()
            except ValueError:
                continue
            if rel.startswith("cursor/") or "/cursor/" in f"/{rel}/":
                continue
            out.append((p, platform))
    return out


def _unique_dest(raw: Path, name: str, platform: str) -> Path:
    dest = raw / name
    if not dest.exists():
        return dest
    stem = Path(name).stem
    suffix = Path(name).suffix
    alt = raw / f"{stem}__from-{platform}{suffix}"
    if not alt.exists():
        return alt
    n = 2
    while True:
        cand = raw / f"{stem}__from-{platform}-{n}{suffix}"
        if not cand.exists():
            return cand
        n += 1


def run_raw_sync_screens(vault: Path, *, dry_run: bool = False) -> dict[str, Any]:
    src_root = find_screens_source(vault)
    dest = vault / "Raw" / "скрины"
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "source": str(src_root) if src_root else None,
        "linked": 0,
        "copied": 0,
        "skipped_existing": 0,
        "errors": 0,
    }
    if src_root is None:
        result["ok"] = False
        result["error"] = "screens_source_missing"
        return result

    source_images = [
        p for p in src_root.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    ]
    result["source_images"] = len(source_images)

    if dry_run:
        result["would_sync"] = sum(1 for p in source_images if not (dest / p.name).exists())
        return result

    dest.mkdir(parents=True, exist_ok=True)
    for p in source_images:
        target = dest / p.name
        if target.exists():
            result["skipped_existing"] += 1
            continue
        try:
            os.link(p, target)
            result["linked"] += 1
        except OSError:
            try:
                shutil.copy2(p, target)
                result["copied"] += 1
            except OSError as exc:
                logging.warning("raw-sync-screens skip %s: %s", p.name, exc)
                result["errors"] += 1
    result["ok"] = result["errors"] == 0
    result["dest_images"] = sum(
        1 for p in dest.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )
    return result


def run_raw_refill_exports(
    vault: Path,
    *,
    dry_run: bool = False,
    max_exports: int = 0,
) -> dict[str, Any]:
    exports_root = vault.parent / "Экспорты чатов"
    cursor_before = snapshot_cursor_exports(exports_root)
    candidates = collect_export_sources(exports_root)
    if max_exports > 0:
        candidates = candidates[:max_exports]

    raw = vault / "Raw"
    plan = [f"{hint}:{src.name}" for src, hint in candidates]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_restore_exports": len(plan),
            "restore_sample": plan[:20],
            "cursor_exports_before": cursor_before,
        }

    raw.mkdir(parents=True, exist_ok=True)
    restored = 0
    skipped_dup = 0
    for src, platform in candidates:
        dest = _unique_dest(raw, src.name, platform)
        if dest.exists():
            try:
                if dest.stat().st_size == src.stat().st_size:
                    skipped_dup += 1
                    continue
            except OSError:
                pass
        try:
            shutil.copy2(src, dest)
            restored += 1
        except OSError as exc:
            logging.warning("raw-refill-exports skip %s: %s", src.name, exc)

    cursor_after = snapshot_cursor_exports(exports_root)
    cursor_ok = cursor_before["sha"] == cursor_after["sha"] and cursor_before["count"] == cursor_after["count"]
    if not cursor_ok:
        logging.error("raw-refill-exports CRITICAL: cursor/ changed")

    return {
        "ok": cursor_ok,
        "dry_run": False,
        "restored_exports": restored,
        "skipped_duplicate_exports": skipped_dup,
        "raw_md_count": sum(1 for p in raw.glob("*.md") if p.is_file()),
        "cursor_exports_before": cursor_before,
        "cursor_exports_after": cursor_after,
        "cursor_unchanged": cursor_ok,
    }

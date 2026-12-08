"""Delete flat Raw/{bot}-*.md dumps after successful clean→distill→intake.

Keeps Raw/cursor/, Raw/_machine/, Raw/_*.md. Failed sources go to quarantine list, not rm.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

from .chat_clean import CHATBOT_FILENAME_PREFIXES, CURSOR_ROOT, load_state as load_clean_state
from .chat_distill import load_state as load_distill_state
from .intake import load_state as load_intake_state

QUARANTINE_REL = "Raw/_machine/raw-drain-quarantine.jsonl"


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _is_flat_bot_dump(vault: Path, path: Path) -> bool:
    if not path.is_file() or path.name.startswith("_"):
        return False
    try:
        rel = path.relative_to(vault).as_posix()
    except ValueError:
        return False
    if rel.startswith(CURSOR_ROOT + "/") or rel == CURSOR_ROOT:
        return False
    if "/_machine/" in f"/{rel}/" or rel.startswith("Raw/_machine/"):
        return False
    # Flat Raw/{bot}-*.md
    if path.parent == vault / "Raw":
        lower = path.name.lower()
        return any(lower.startswith(p) for p in CHATBOT_FILENAME_PREFIXES)
    # chat-export-promo dumps under Raw/chat-export-promo/
    if rel.startswith("Raw/chat-export-promo/"):
        return path.suffix.lower() == ".md"
    return False


def _clean_item_for_source(clean: dict[str, Any], source_rel: str) -> dict[str, Any]:
    items = clean.get("items") or {}
    if source_rel in items:
        return dict(items[source_rel])
    # Legacy nested paths (Raw/claude/foo.md) after flatten to Raw/foo.md
    name = Path(source_rel).name
    for plat in ("claude", "chatgpt", "deepseek", "grok", "copilot"):
        legacy = f"Raw/{plat}/{name}"
        if legacy in items:
            return dict(items[legacy])
    # Match by cleaned basename
    for _k, item in items.items():
        crel = str(item.get("cleaned_rel") or "")
        if crel and Path(crel).name == name:
            return dict(item)
    return {}


def _source_ok_to_drain(
    source_rel: str,
    *,
    clean: dict[str, Any],
    distill: dict[str, Any],
    intake: dict[str, Any],
) -> tuple[bool, str]:
    citem = _clean_item_for_source(clean, source_rel)
    cstatus = str(citem.get("status") or "")
    if cstatus not in {"cleaned", "skipped_dup"}:
        return False, f"clean_status={cstatus or 'missing'}"

    cleaned_rel = str(citem.get("cleaned_rel") or "").strip()
    if not cleaned_rel and cstatus != "skipped_dup":
        return False, "no_cleaned_rel"

    ditems = distill.get("items") or {}
    ditem = ditems.get(cleaned_rel) if cleaned_rel else None
    if ditem is None:
        ditem = ditems.get(source_rel)
    dstatus = str((ditem or {}).get("status") or "")
    if dstatus == "failed":
        return False, "distill_status=failed"
    if ditem is None:
        return False, "distill_missing"
    if dstatus == "empty":
        return True, "empty_distill"
    if dstatus not in {"distilled", "empty"}:
        return False, f"distill_status={dstatus or 'missing'}"

    distilled_rels = list((ditem or {}).get("distilled_rels") or [])
    if not distilled_rels:
        return True, "distilled_no_cards"

    iitems = intake.get("items") or {}
    promoted = failed = pending = 0
    for drel in distilled_rels:
        st = str((iitems.get(drel) or {}).get("status") or "pending")
        if st == "promoted":
            promoted += 1
        elif st == "failed":
            failed += 1
        elif st == "review":
            pending += 1
        else:
            pending += 1
    if pending > 0:
        return False, f"intake_pending={pending}"
    if promoted > 0:
        return True, f"intake_promoted={promoted}_failed={failed}"
    if failed > 0:
        return False, f"intake_all_failed={failed}"
    return False, "intake_unknown"


def run_raw_drain(
    vault: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Delete eligible flat bot dumps. Never touches Raw/cursor or _machine content."""
    clean = load_clean_state(vault)
    distill = load_distill_state(vault)
    intake = load_intake_state(vault)

    raw_root = vault / "Raw"
    candidates: list[Path] = []
    if raw_root.is_dir():
        for path in sorted(raw_root.rglob("*.md")):
            if _is_flat_bot_dump(vault, path):
                candidates.append(path)

    deleted: list[str] = []
    quarantined: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    qpath = vault / QUARANTINE_REL
    qpath.parent.mkdir(parents=True, exist_ok=True)

    for path in candidates:
        rel = path.relative_to(vault).as_posix()
        ok, reason = _source_ok_to_drain(rel, clean=clean, distill=distill, intake=intake)
        if force and not ok and reason.startswith("intake_"):
            # force: still drain if cleaned at least
            cstatus = str(((clean.get("items") or {}).get(rel) or {}).get("status") or "")
            if cstatus in {"cleaned", "skipped_dup"}:
                ok, reason = True, f"force+{reason}"
        if not ok:
            entry = {"rel": rel, "reason": reason, "at": now_utc()}
            quarantined.append(entry)
            skipped.append(entry)
            continue
        if dry_run:
            deleted.append(rel)
            logging.info("raw-drain DRY-RUN would delete %s (%s)", rel, reason)
            continue
        try:
            path.unlink()
            deleted.append(rel)
            logging.info("raw-drain deleted %s (%s)", rel, reason)
        except OSError as exc:
            entry = {"rel": rel, "reason": f"unlink:{exc}", "at": now_utc()}
            quarantined.append(entry)
            logging.warning("raw-drain failed %s: %s", rel, exc)

    if quarantined and not dry_run:
        with qpath.open("a", encoding="utf-8") as fh:
            for row in quarantined:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # Acceptance helpers
    remaining_flat = [
        p.relative_to(vault).as_posix()
        for p in (raw_root.glob("*.md") if raw_root.is_dir() else [])
        if _is_flat_bot_dump(vault, p)
    ]
    cursor_ok = (vault / "Raw" / "cursor").is_dir()

    return {
        "ok": True,
        "dry_run": dry_run,
        "candidates": len(candidates),
        "deleted": deleted,
        "deleted_count": len(deleted),
        "quarantined_count": len(quarantined),
        "skipped": skipped[:50],
        "remaining_flat": remaining_flat,
        "cursor_present": cursor_ok,
        "acceptance": {
            "flat_bots_gone": len(remaining_flat) == 0,
            "cursor_ok": cursor_ok,
        },
    }

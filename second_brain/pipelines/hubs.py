"""Update family _HOME hubs with recent notes (dry-run by default)."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..gpu_lock import acquire_gpu
from ..obsidian_format import write_vault_bases_and_canvas
from ..tools import tool_obsidian_put

FAMILIES = [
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
    "Promotion",
    "Wiki",
]

SECTION_MARK = "## Недавнее (agent)"


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def state_path(vault: Path) -> Path:
    return vault / "Wiki" / "_machine" / "hubs-state.json"


def load_state(vault: Path) -> dict[str, Any]:
    path = state_path(vault)
    if not path.exists():
        return {"version": 1, "families": {}, "updated_at": None}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(vault: Path, state: dict[str, Any]) -> None:
    path = state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = now_utc()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _recent_notes(family_dir: Path, *, limit: int = 8) -> list[tuple[float, str]]:
    """Return (mtime, vault-relative path) for notes under vault/Family/."""
    if not family_dir.is_dir():
        return []
    vault = family_dir.parent
    scored: list[tuple[float, str]] = []
    for path in family_dir.rglob("*.md"):
        if not path.is_file():
            continue
        if path.name.startswith("_") or "/_machine/" in path.as_posix():
            continue
        scored.append((path.stat().st_mtime, path.relative_to(vault).as_posix()))
    scored.sort(reverse=True)
    return scored[:limit]


def _upsert_section(body: str, bullet_lines: list[str]) -> str:
    block = SECTION_MARK + "\n\n" + "\n".join(bullet_lines) + "\n"
    if SECTION_MARK in body:
        parts = body.split(SECTION_MARK, 1)
        head = parts[0].rstrip() + "\n\n"
        rest = parts[1]
        # drop old section until next ## or EOF
        m = re.search(r"\n## ", rest)
        tail = rest[m.start() :] if m else ""
        return head + block + (tail.lstrip("\n") if tail else "")
    return body.rstrip() + "\n\n" + block + "\n"


def run_hubs_update(
    vault: Path,
    *,
    apply: bool = False,
    families: list[str] | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "hubs-update")
    try:
        state = load_state(vault)
        targets = families or FAMILIES
        planned: list[dict[str, Any]] = []
        for fam in targets:
            home_rel = f"{fam}/_HOME.md"
            home_path = vault / home_rel
            if not home_path.exists():
                planned.append({"family": fam, "status": "skip", "reason": "no_home"})
                continue
            recent = _recent_notes(vault / fam, limit=limit)
            bullets = [f"- [[{p}]]" for _, p in recent if not p.endswith("/_HOME.md")]
            if not bullets:
                planned.append({"family": fam, "status": "skip", "reason": "no_recent"})
                continue
            raw = home_path.read_text(encoding="utf-8", errors="replace")
            new_body = _upsert_section(raw, bullets)
            entry = {
                "family": fam,
                "home": home_rel,
                "recent": [p for _, p in recent],
                "changed": new_body != raw,
            }
            if apply and entry["changed"]:
                tool_obsidian_put(home_rel, new_body if new_body.endswith("\n") else new_body + "\n")
                entry["status"] = "written"
                state.setdefault("families", {})[fam] = {"updated_at": now_utc(), "recent": entry["recent"]}
            else:
                entry["status"] = "planned" if entry["changed"] else "unchanged"
            planned.append(entry)
        bases_canvas_out: dict[str, Any] = {}
        if apply:
            save_state(vault, state)
            try:
                bases_canvas_out = write_vault_bases_and_canvas(vault, targets)
            except Exception as exc:  # noqa: BLE001
                logging.warning("write_vault_bases_and_canvas failed: %s", exc)
        logging.info("hubs-update apply=%s items=%s", apply, len(planned))
        return {"ok": True, "apply": apply, "items": planned, "bases_canvas": bases_canvas_out}
    finally:
        lock.release()

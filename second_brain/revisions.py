"""Pre-image store under Raw/_machine/revisions/ for maintain restore/rollback."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .safety import is_protected_vault_rel

REVISIONS_REL = "Raw/_machine/revisions"
META_SUFFIX = ".json"


def revisions_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "revisions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def maintain_log_path(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "log" / "current"
    path.mkdir(parents=True, exist_ok=True)
    return path / "maintain.jsonl"


def append_maintain_log(vault: Path, record: dict[str, Any]) -> None:
    path = maintain_log_path(vault)
    row = {"ts": _now_stamp(), **record}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_stem(rel: str) -> str:
    base = Path(rel).name
    stem = base[:-3] if base.endswith(".md") else base
    stem = re.sub(r"[^\w.\-]+", "_", stem, flags=re.UNICODE).strip("._") or "note"
    return stem[:80]


def _sha8(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:8]


def read_vault_note(vault: Path, rel: str) -> str | None:
    norm = (rel or "").replace("\\", "/").lstrip("/")
    if not norm:
        return None
    path = vault / norm
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def snapshot_before_write(
    vault: Path,
    rel: str,
    *,
    op: str = "overwrite",
    command: str = "",
) -> dict[str, Any] | None:
    """
    Copy current note content into revisions/ before overwrite or delete.
    Returns meta dict, or None if nothing to snapshot / protected / missing.
    """
    norm = (rel or "").replace("\\", "/").lstrip("/")
    if not norm:
        return None
    if is_protected_vault_rel(norm):
        return None
    if norm.startswith(f"{REVISIONS_REL}/"):
        return None
    body = read_vault_note(vault, norm)
    if body is None:
        return None
    sha = _sha8(body)
    latest = list_revisions(vault, rel=norm, limit=1)
    if latest and str(latest[0].get("prev_sha") or "") == sha:
        return latest[0]
    ts = _now_stamp()
    stem = _safe_stem(norm)
    rev_id = f"{ts}__{sha}__{stem}"
    rev_dir = revisions_dir(vault)
    md_path = rev_dir / f"{rev_id}.md"
    meta_path = rev_dir / f"{rev_id}{META_SUFFIX}"
    if not md_path.exists():
        md_path.write_text(body, encoding="utf-8")
    meta = {
        "id": rev_id,
        "rel": norm,
        "op": op,
        "command": command or "",
        "ts": ts,
        "bytes": len(body.encode("utf-8")),
        "prev_sha": sha,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    append_maintain_log(
        vault,
        {"event": "snapshot", "id": rev_id, "rel": norm, "op": op, "command": command or ""},
    )
    return meta


def list_revisions(
    vault: Path,
    *,
    rel: str | None = None,
    since: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    rev_dir = revisions_dir(vault)
    items: list[dict[str, Any]] = []
    for meta_path in sorted(rev_dir.glob(f"*{META_SUFFIX}"), reverse=True):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        if rel:
            want = rel.replace("\\", "/").lstrip("/")
            if str(meta.get("rel") or "") != want:
                continue
        if since:
            ts = str(meta.get("ts") or "")
            if ts < since:
                continue
        items.append(meta)
        if len(items) >= max(1, limit):
            break
    return items


def _assert_under(base: Path, target: Path) -> Path:
    base_r = base.resolve()
    target_r = target.resolve()
    try:
        target_r.relative_to(base_r)
    except ValueError as exc:
        raise PermissionError(f"path escapes revisions dir: {target}") from exc
    return target_r


def load_revision(vault: Path, rev_id: str) -> tuple[dict[str, Any], str]:
    rid = (rev_id or "").strip()
    if rid.endswith(".md"):
        rid = rid[:-3]
    if rid.endswith(META_SUFFIX):
        rid = rid[: -len(META_SUFFIX)]
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        raise PermissionError(f"invalid revision id: {rev_id}")
    rev_dir = revisions_dir(vault)
    meta_path = _assert_under(rev_dir, rev_dir / f"{rid}{META_SUFFIX}")
    md_path = _assert_under(rev_dir, rev_dir / f"{rid}.md")
    if not meta_path.is_file() or not md_path.is_file():
        raise FileNotFoundError(f"revision not found: {rid}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    body = md_path.read_text(encoding="utf-8", errors="replace")
    return meta, body


def restore_revision(
    vault: Path,
    *,
    rev_id: str | None = None,
    rel: str | None = None,
    command: str = "maintain-restore",
    apply: bool = False,
) -> dict[str, Any]:
    if rev_id:
        meta, body = load_revision(vault, rev_id)
    elif rel:
        items = list_revisions(vault, rel=rel, limit=1)
        if not items:
            raise FileNotFoundError(f"no revisions for rel={rel}")
        meta, body = load_revision(vault, str(items[0]["id"]))
    else:
        raise ValueError("restore requires --id or --rel")
    target_rel = str(meta.get("rel") or "").replace("\\", "/").lstrip("/")
    if not target_rel:
        raise ValueError("revision meta missing rel")
    if is_protected_vault_rel(target_rel):
        raise PermissionError(f"restore forbidden for protected path: {target_rel}")
    vault_r = vault.resolve()
    target_abs = (vault_r / target_rel).resolve()
    try:
        target_abs.relative_to(vault_r)
    except ValueError as exc:
        raise PermissionError(f"restore path outside vault: {target_rel}") from exc
    out: dict[str, Any] = {
        "ok": True,
        "dry_run": not apply,
        "id": meta.get("id"),
        "rel": target_rel,
        "bytes": len(body.encode("utf-8")),
    }
    if not apply:
        return out
    # Snapshot current before restore
    snapshot_before_write(vault, target_rel, op="pre_restore", command=command)
    from . import config
    from .tools import tool_obsidian_put

    prev_vault = config.env("SECOND_BRAIN_VAULT", "")
    import os

    os.environ["SECOND_BRAIN_VAULT"] = str(vault)
    try:
        restored_body = body if body.endswith("\n") else body + "\n"
        tool_obsidian_put(target_rel, restored_body)
        target = vault / target_rel
        if not target.is_file() or target.read_text(encoding="utf-8", errors="replace") != restored_body:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(restored_body, encoding="utf-8")
    finally:
        if prev_vault:
            os.environ["SECOND_BRAIN_VAULT"] = prev_vault
        else:
            os.environ.pop("SECOND_BRAIN_VAULT", None)
    append_maintain_log(
        vault,
        {"event": "restore", "id": meta.get("id"), "rel": target_rel, "command": command},
    )
    out["applied"] = True
    return out


def rollback_window(
    vault: Path,
    *,
    since: str,
    command_filter: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Restore the oldest snapshot per rel in the window (revert later overwrites)."""
    if not since:
        raise ValueError("rollback requires --since (YYYYMMDDTHHMMSSZ)")
    items = list_revisions(vault, since=since, limit=5000)
    if command_filter:
        items = [m for m in items if str(m.get("command") or "") == command_filter]
    # Group by rel; pick earliest in window (oldest ts) as the content to restore to
    by_rel: dict[str, dict[str, Any]] = {}
    for meta in reversed(items):  # chronological ascending after reverse of reverse-sorted
        rel = str(meta.get("rel") or "")
        if not rel or is_protected_vault_rel(rel):
            continue
        prev = by_rel.get(rel)
        if prev is None or str(meta.get("ts") or "") < str(prev.get("ts") or ""):
            by_rel[rel] = meta
    planned = sorted(by_rel.values(), key=lambda m: str(m.get("ts") or ""))
    results: list[dict[str, Any]] = []
    for meta in planned:
        rid = str(meta.get("id") or "")
        try:
            results.append(
                restore_revision(
                    vault,
                    rev_id=rid,
                    command="maintain-rollback",
                    apply=apply,
                )
            )
        except Exception as exc:  # noqa: BLE001
            results.append({"ok": False, "id": rid, "rel": meta.get("rel"), "error": str(exc)})
    if apply:
        append_maintain_log(
            vault,
            {
                "event": "rollback",
                "since": since,
                "command_filter": command_filter or "",
                "apply": True,
                "count": len(results),
            },
        )
    return {
        "ok": all(r.get("ok") for r in results) if results else True,
        "dry_run": not apply,
        "since": since,
        "count": len(results),
        "results": results,
    }


def gc_snapshots(vault: Path, *, keep_per_note: int = 5) -> dict[str, Any]:
    """Keep the newest N revision snapshots per note; delete older meta+md pairs."""
    keep = max(1, int(keep_per_note))
    rev_dir = revisions_dir(vault)
    by_rel: dict[str, list[dict[str, Any]]] = {}
    for meta_path in rev_dir.glob(f"*{META_SUFFIX}"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        rel = str(meta.get("rel") or "").strip()
        if not rel:
            continue
        meta["_meta_path"] = str(meta_path)
        by_rel.setdefault(rel, []).append(meta)
    deleted = 0
    for rel, items in by_rel.items():
        items.sort(key=lambda m: str(m.get("ts") or ""), reverse=True)
        for old in items[keep:]:
            rid = str(old.get("id") or "")
            meta_path = Path(str(old.get("_meta_path") or ""))
            md_path = rev_dir / f"{rid}.md"
            try:
                if meta_path.is_file():
                    meta_path.unlink()
                if md_path.is_file():
                    md_path.unlink()
                deleted += 1
            except OSError:
                continue
    return {"ok": True, "deleted": deleted, "keep_per_note": keep}

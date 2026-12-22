"""Contradiction scan, refactor apply, and maintain rollback / mass-delete / quarantine."""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from .. import config
from ..gpu_lock import acquire_gpu
from ..revisions import (
    append_maintain_log,
    list_revisions,
    restore_revision,
    rollback_window,
    snapshot_before_write,
)
from ..safety import (
    PLANNER_DELETE_PREFIXES,
    assert_obsidian_writable,
    is_protected_vault_rel,
)
from ..wiki_schema import verify_wiki_markdown

_T = TypeVar("_T")


def _with_vault_env(vault: Path, fn: Callable[[], _T]) -> _T:
    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault)
    try:
        return fn()
    finally:
        if prev is not None:
            os.environ["SECOND_BRAIN_VAULT"] = prev
        else:
            os.environ.pop("SECOND_BRAIN_VAULT", None)


def _delete_vault_note(vault: Path, rel: str) -> None:
    from ..tools import obsidian_request, tool_vault_delete_safe, vault_url_path

    def _run() -> None:
        try:
            tool_vault_delete_safe(rel)
        except PermissionError:
            try:
                obsidian_request("DELETE", f"/vault/{vault_url_path(rel)}", timeout=6)
            except Exception:  # noqa: BLE001
                pass
        path = vault / rel
        if path.is_file():
            path.unlink(missing_ok=True)

    _with_vault_env(vault, _run)

TITLE_RE = re.compile(r"^#\s+(.+)$", re.M)


def _family_roots() -> tuple[str, ...]:
    roots = list(config.vault_families())
    for extra in ("Wiki", "Promotion"):
        if extra not in roots:
            roots.append(extra)
    return tuple(roots)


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
    for root_name in _family_roots():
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

        # Append open queue bullets (via Obsidian MCP / REST primary, FS fallback inside tool_obsidian_put)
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
                    from ..tools import tool_obsidian_put

                    assert_obsidian_writable(queue_rel)
                    _with_vault_env(vault, lambda: tool_obsidian_put(queue_rel, body if body.endswith("\n") else body + "\n"))
                except Exception as exc:  # noqa: BLE001
                    logging.warning("queue obsidian put failed: %s", exc)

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
        from ..tools import tool_obsidian_put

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


WIKI_MASS_DELETE_EXTRA = (
    "Wiki/Concepts/",
    "Wiki/Technologies/",
    "Wiki/Terms/",
)


def _mass_delete_allowed(rel: str, *, allow_wiki_cards: bool) -> bool:
    norm = rel.replace("\\", "/").lstrip("/")
    if is_protected_vault_rel(norm):
        return False
    for prefix in PLANNER_DELETE_PREFIXES:
        if norm.startswith(prefix):
            return True
    if allow_wiki_cards:
        for prefix in WIKI_MASS_DELETE_EXTRA:
            if norm.startswith(prefix):
                return True
    return False


def _maintain_revisions_body(
    vault: Path,
    *,
    rel: str | None = None,
    since: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    items = list_revisions(vault, rel=rel, since=since, limit=limit)
    return {"ok": True, "count": len(items), "revisions": items}


def run_maintain_revisions(
    vault: Path,
    *,
    rel: str | None = None,
    since: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        return _maintain_revisions_body(vault, rel=rel, since=since, limit=limit)
    finally:
        lock.release()


def _maintain_restore_body(
    vault: Path,
    *,
    rev_id: str | None = None,
    rel: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    return restore_revision(vault, rev_id=rev_id, rel=rel, apply=apply)


def run_maintain_restore(
    vault: Path,
    *,
    rev_id: str | None = None,
    rel: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        return _maintain_restore_body(vault, rev_id=rev_id, rel=rel, apply=apply)
    finally:
        lock.release()


def _maintain_rollback_body(
    vault: Path,
    *,
    since: str,
    command: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    return rollback_window(vault, since=since, command_filter=command, apply=apply)


def run_maintain_rollback(
    vault: Path,
    *,
    since: str,
    command: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        return _maintain_rollback_body(vault, since=since, command=command, apply=apply)
    finally:
        lock.release()


def run_maintain_mass_delete(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    globs: list[str] | None = None,
    allow_wiki_cards: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        max_batch = config.maintain_max_delete_batch()
        candidates: list[str] = []
        seen: set[str] = set()
        for prefix in prefixes or []:
            pref = prefix.replace("\\", "/").lstrip("/")
            if not pref:
                continue
            root = vault / pref
            if root.is_file():
                rel = root.relative_to(vault).as_posix()
                if rel not in seen:
                    candidates.append(rel)
                    seen.add(rel)
                continue
            if not root.is_dir():
                continue
            for path in root.rglob("*.md"):
                if not path.is_file():
                    continue
                rel = path.relative_to(vault).as_posix()
                if "/_machine/" in f"/{rel}/" and not rel.startswith("Wiki/_machine/drafts/"):
                    if not rel.startswith("Raw/_machine/"):
                        continue
                if rel in seen:
                    continue
                candidates.append(rel)
                seen.add(rel)
        for pattern in globs or []:
            pat = pattern.replace("\\", "/").lstrip("/")
            for path in vault.rglob("*.md"):
                if not path.is_file():
                    continue
                rel = path.relative_to(vault).as_posix()
                if not fnmatch.fnmatch(rel, pat):
                    continue
                if rel in seen:
                    continue
                candidates.append(rel)
                seen.add(rel)

        allowed: list[str] = []
        refused: list[dict[str, str]] = []
        for rel in candidates:
            if is_protected_vault_rel(rel):
                refused.append({"rel": rel, "reason": "protected"})
                continue
            if not _mass_delete_allowed(rel, allow_wiki_cards=allow_wiki_cards):
                refused.append({"rel": rel, "reason": "not_allowlisted"})
                continue
            allowed.append(rel)

        if len(allowed) > max_batch:
            return {
                "ok": False,
                "error": f"batch {len(allowed)} exceeds max_delete_batch={max_batch}",
                "dry_run": not apply,
                "would_delete": allowed[:max_batch],
                "refused": refused[:20],
                "count": len(allowed),
            }

        deleted: list[str] = []
        if apply:
            for rel in allowed:
                snapshot_before_write(vault, rel, op="delete", command="maintain-mass-delete")
                path = vault / rel
                if path.is_file():
                    _delete_vault_note(vault, rel)
                    deleted.append(rel)
            append_maintain_log(
                vault,
                {
                    "event": "mass_delete",
                    "apply": True,
                    "count": len(deleted),
                    "paths": deleted[:50],
                },
            )
        else:
            append_maintain_log(
                vault,
                {
                    "event": "mass_delete",
                    "apply": False,
                    "count": len(allowed),
                    "paths": allowed[:50],
                },
            )

        return {
            "ok": True,
            "dry_run": not apply,
            "count": len(deleted) if apply else len(allowed),
            "deleted": deleted if apply else [],
            "would_delete": [] if apply else allowed,
            "refused": refused[:40],
        }
    finally:
        lock.release()


def _maintain_quarantine_body(
    vault: Path,
    *,
    action: str = "list",
    apply: bool = False,
    limit: int = 40,
) -> dict[str, Any]:
    """Move schema-broken Wiki pages into Wiki/_machine/quarantine/ (with revision copy)."""
    qdir = vault / "Wiki" / "_machine" / "quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    if action == "list":
        files = sorted(p.relative_to(vault).as_posix() for p in qdir.rglob("*.md") if p.is_file())
        return {"ok": True, "action": "list", "count": len(files), "paths": files[:limit]}
    if action == "restore":
        restored: list[str] = []
        for path in sorted(qdir.rglob("*.md")):
            if not path.is_file():
                continue
            meta_path = path.with_suffix(".json")
            target_rel = ""
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    target_rel = str(meta.get("rel") or "")
                except (OSError, json.JSONDecodeError):
                    target_rel = ""
            if not target_rel:
                continue
            if is_protected_vault_rel(target_rel):
                continue
            if not apply:
                restored.append(target_rel)
                continue
            snapshot_before_write(vault, target_rel, op="pre_quarantine_restore", command="maintain-quarantine")
            from ..tools import tool_obsidian_put

            body_q = path.read_text(encoding="utf-8", errors="replace")
            restored_text = body_q if body_q.endswith("\n") else body_q + "\n"
            _with_vault_env(vault, lambda: tool_obsidian_put(target_rel, restored_text))
            dest = vault / target_rel
            if not dest.is_file() or dest.read_text(encoding="utf-8", errors="replace") != restored_text:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(restored_text, encoding="utf-8")
            path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            restored.append(target_rel)
        return {
            "ok": True,
            "action": "restore",
            "dry_run": not apply,
            "count": len(restored),
            "paths": restored[:limit],
        }

    broken: list[dict[str, Any]] = []
    for kind_dir, kind in (
        ("Technologies", "technology"),
        ("Concepts", "concept"),
        ("Terms", "term"),
    ):
        root = vault / "Wiki" / kind_dir
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            if not path.is_file() or path.name.startswith("_"):
                continue
            rel = path.relative_to(vault).as_posix()
            body = path.read_text(encoding="utf-8", errors="replace")
            problems = verify_wiki_markdown(kind, path.stem, body)
            if problems:
                broken.append({"rel": rel, "kind": kind, "problems": problems[:8]})
            if len(broken) >= limit:
                break
        if len(broken) >= limit:
            break

    moved: list[str] = []
    if apply:
        for item in broken:
            rel = item["rel"]
            src = vault / rel
            if not src.is_file():
                continue
            snapshot_before_write(vault, rel, op="quarantine", command="maintain-quarantine")
            dest_name = rel.replace("/", "__")
            dest = qdir / dest_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            _delete_vault_note(vault, rel)
            (qdir / f"{dest_name}.json").write_text(
                json.dumps(
                    {"rel": rel, "kind": item["kind"], "problems": item["problems"]},
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            moved.append(rel)
        append_maintain_log(
            vault,
            {"event": "quarantine", "apply": True, "count": len(moved), "paths": moved[:40]},
        )

    return {
        "ok": True,
        "action": "quarantine",
        "dry_run": not apply,
        "count": len(moved) if apply else len(broken),
        "moved": moved if apply else [],
        "broken": broken if not apply else [],
    }


def run_maintain_quarantine(
    vault: Path,
    *,
    action: str = "list",
    apply: bool = False,
    limit: int = 40,
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "maintain")
    try:
        return _maintain_quarantine_body(vault, action=action, apply=apply, limit=limit)
    finally:
        lock.release()

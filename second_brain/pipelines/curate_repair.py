"""Repair the damage of curate-raw runs that saved scaffolds or agent status reports as notes.

Dry-run by default. --apply restores the notes' sources from the chat-export archive into Raw/
(so curate-raw picks them up again), marks the notes status: draft, strips Wiki context lines that
point at those notes or at missing notes, and reverts Wiki revisions by timestamp prefix.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

from ..revisions import list_revisions, load_revision, snapshot_before_write
from ..thought_schema import agent_status_hits, placeholder_count
from .curation import load_curation_state, save_curation_state
from .thought import exports_dir
from .wiki_link import _frontmatter_sources

_SKIP_TOP = {"Raw", "Wiki", "Важно"}
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_TYPE_RE = re.compile(r'(?m)^type:\s*"?([\w-]+)"?\s*$')
_STATUS_RE = re.compile(r'(?m)^status:\s*"?([\w-]+)"?\s*$')
_FROM_LINE_RE = re.compile(r"(?m)^- Из \[\[([^\]|#]+)(?:[|#][^\]]*)?\]\].*\n?")
_TOOL_NARRATION_RE = re.compile(r"\b(obsidian_list|obsidian_get|vault_rag|vault_grep|wiki_toc)\b")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def find_broken_notes(vault: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(vault.rglob("*.md")):
        rel = path.relative_to(vault).as_posix()
        if rel.split("/", 1)[0] in _SKIP_TOP or path.name.startswith("_"):
            continue
        body = _read(path)
        fm = _FRONTMATTER_RE.match(body)
        kind = _TYPE_RE.search(fm.group(1)) if fm else None
        if not kind or "thought" not in kind.group(1):
            continue
        placeholders = placeholder_count(body)
        status = agent_status_hits(body)
        if placeholders or status:
            out.append(
                {
                    "rel": rel,
                    "placeholders": placeholders,
                    "status_report": status,
                    "sources": _frontmatter_sources(body),
                }
            )
    return out


def _mark_draft(body: str) -> str:
    fm = _FRONTMATTER_RE.match(body)
    if not fm:
        return body
    head = fm.group(1)
    if _STATUS_RE.search(head):
        head = _STATUS_RE.sub('status: "draft"', head, count=1)
    else:
        head += '\nstatus: "draft"'
    return f"---\n{head}\n---\n" + body[fm.end() :]


def _note_index(vault: Path) -> tuple[set[str], set[str]]:
    rels: set[str] = set()
    stems: set[str] = set()
    for path in vault.rglob("*.md"):
        rels.add(path.relative_to(vault).as_posix()[:-3])
        stems.add(path.stem)
    return rels, stems


def _strip_wiki_lines(body: str, broken: set[str], rels: set[str], stems: set[str]) -> tuple[str, int]:
    removed = 0

    def _drop(match: re.Match[str]) -> str:
        nonlocal removed
        target = match.group(1).strip().removesuffix(".md")
        missing = target not in rels and target.rsplit("/", 1)[-1] not in stems
        if target in broken or missing or _TOOL_NARRATION_RE.search(match.group(0)):
            removed += 1
            return ""
        return match.group(0)

    return _FROM_LINE_RE.sub(_drop, body), removed


def _write(vault: Path, rel: str, body: str) -> None:
    if snapshot_before_write(vault, rel, op="overwrite", command="curate-repair") is None:
        raise RuntimeError(f"revision snapshot failed for {rel}; refusing to overwrite")
    (vault / rel).write_text(body, encoding="utf-8")


def run_curate_repair(vault: Path, *, apply: bool = False, revert_prefixes: list[str] | None = None) -> dict[str, Any]:
    notes = find_broken_notes(vault)
    archive = exports_dir(vault)
    state = load_curation_state(vault)
    failed = state.get("failed_attempts") or {}
    changed = 0

    restore_raw: list[str] = []
    unrecoverable: list[dict[str, str]] = []
    requeue: set[str] = set()
    for note in notes:
        for source in note["sources"]:
            name = Path(source).name
            raw_rel = f"Raw/{name}"
            export = archive / name
            if not export.is_file():
                unrecoverable.append({"note": note["rel"], "source": source})
                continue
            requeue.add(raw_rel)
            if not (vault / raw_rel).is_file():
                restore_raw.append(raw_rel)
                if apply:
                    shutil.copy2(export, vault / raw_rel)
                    changed += 1
        body = _read(vault / note["rel"])
        drafted = _mark_draft(body)
        if apply and drafted != body:
            _write(vault, note["rel"], drafted)
            changed += 1

    cleared = sorted(rel for rel in requeue if rel in failed)
    if apply and cleared:
        for rel in cleared:
            failed.pop(rel, None)
        save_curation_state(vault, state)
        changed += len(cleared)

    broken = {n["rel"].removesuffix(".md") for n in notes}
    rels, stems = _note_index(vault)

    revert: list[str] = []
    for prefix in revert_prefixes or []:
        for meta in list_revisions(vault, since=prefix, limit=10_000):
            rid = str(meta.get("id") or "")
            rel = str(meta.get("rel") or "")
            if not rid.startswith(f"{prefix}__") or not rel.startswith("Wiki/") or meta.get("op") != "overwrite":
                continue
            revert.append(rid)
            _meta, old_body = load_revision(vault, rid)
            target, _removed = _strip_wiki_lines(old_body.rstrip("\n") + "\n", broken, rels, stems)
            current = _read(vault / rel) if (vault / rel).is_file() else ""
            if apply and current != target:
                _write(vault, rel, target)
                changed += 1

    wiki_lines: dict[str, int] = {}
    wiki_root = vault / "Wiki"
    for path in sorted(wiki_root.rglob("*.md")) if wiki_root.is_dir() else []:
        rel = path.relative_to(vault).as_posix()
        body = _read(path)
        cleaned, removed = _strip_wiki_lines(body, broken, rels, stems)
        if not removed:
            continue
        wiki_lines[rel] = removed
        if apply:
            _write(vault, rel, cleaned)
            changed += 1

    report = {
        "ok": True,
        "dry_run": not apply,
        "broken_notes": notes,
        "restore_raw": restore_raw,
        "requeue_cleared": cleared,
        "unrecoverable": unrecoverable,
        "wiki_lines": wiki_lines,
        "revert": sorted(revert),
        "changed": changed,
    }
    logging.info(
        "[curate-repair] dry_run=%s broken=%s restore_raw=%s unrecoverable=%s wiki_pages=%s revert=%s changed=%s",
        not apply,
        len(notes),
        len(restore_raw),
        len(unrecoverable),
        len(wiki_lines),
        len(revert),
        changed,
    )
    return report

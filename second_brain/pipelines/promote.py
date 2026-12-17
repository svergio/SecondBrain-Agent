"""Promote a durable family note into Promotion/ (never Важно/).

Queue protocol in Promotion/_queue.md — only blocks with `kind: promote`
are drained by run_promote_queued. Contradict / graph-lint are ignored.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..gpu_lock import acquire_gpu
from ..obsidian_format import ensure_frontmatter, strip_frontmatter
from ..safety import assert_obsidian_writable
from ..tools import tool_obsidian_put

TITLE_RE = re.compile(r"^#\s+(.+)$", re.M)
BLOCK_RE = re.compile(
    r"(?ms)^(##\s+[^\n]+)\n(.*?)(?=^##\s+|\Z)"
)
KIND_RE = re.compile(r"(?m)^-\s*kind:\s*(\S+)\s*$")
SOURCE_RE = re.compile(r"(?m)^-\s*source:\s*`([^`]+)`\s*$")
STATUS_RE = re.compile(r"(?m)^-\s*status:\s*(\S+)\s*$")
HEADING_PROMOTE_RE = re.compile(r"(?m)^##\s+\S+\s+[—\-]\s*promote\b", re.I)


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def queue_path(vault: Path) -> Path:
    return vault / "Promotion" / "_queue.md"


_WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _plain_title(title: str) -> str:
    """Strip wikilinks from H1 so Promotion/ filenames stay readable."""
    from ..obsidian_format import parse_wikilink

    def _repl(m: re.Match[str]) -> str:
        target, alias, _heading = parse_wikilink(m.group(1))
        return (alias or Path(target).name).strip()

    value = _WIKI_LINK_RE.sub(_repl, title or "")
    value = re.sub(r"[\r\n\t]+", " ", value).strip()
    return value


def _slug(title: str) -> str:
    value = _plain_title(title)
    value = re.sub(r"[\\/:*?\"<>|#^\[\]]", "-", value)
    value = re.sub(r"\s+", " ", value).strip(" .-")
    value = re.sub(r"-{2,}", "-", value)
    return value[:120] or "promoted"


def _looks_durable(body: str) -> list[str]:
    problems: list[str] = []
    if len(body.strip()) < 400:
        problems.append("too_short")
    # chat residue heuristics
    if body.count("```md\nuser:") + body.count("```\nuser:") > 0:
        problems.append("looks_like_export")
    if "http://localhost" in body or "example.com" in body:
        problems.append("placeholder_urls")
    return problems


def _normalize_rel(rel: str) -> str:
    return rel.replace("\\", "/").lstrip("/")


def _assert_family_source(rel: str) -> None:
    if rel.startswith("Важно/") or rel.startswith("Promotion/"):
        raise PermissionError("promote source must be a family note, not Важно/ or already Promotion/")
    if not any(rel.startswith(f"{f}/") for f in config.vault_families()):
        raise PermissionError(f"promote source must be under family roots: {rel}")


def run_promote(
    vault: Path,
    rel: str,
    *,
    force: bool = False,
    title: str = "",
) -> dict[str, Any]:
    lock = acquire_gpu(vault, "promote")
    try:
        rel = _normalize_rel(rel)
        _assert_family_source(rel)
        src = vault / rel
        if not src.is_file():
            raise FileNotFoundError(rel)
        body = src.read_text(encoding="utf-8", errors="replace")
        problems = _looks_durable(body)
        if problems and not force:
            return {"ok": False, "problems": problems, "rel": rel}
        m = TITLE_RE.search(strip_frontmatter(body))
        note_title = (title or (m.group(1) if m else Path(rel).stem)).strip()
        dest = f"Promotion/{_slug(note_title)}.md"
        assert_obsidian_writable(dest)
        clean_src_body = strip_frontmatter(body).strip()
        canon_raw = f"""# {note_title}

> [!success] Канон второго мозга (Promoted)
> Источник: [[{rel.replace('.md', '')}]] · Promoted: `{now_utc()[:10]}`

## Канон

{clean_src_body[:8000]}

## Почему promote

- source durable family note
- promoted_at: {now_utc()}

## Источник

- [[{rel.replace('.md', '')}]]

## Связанные

- [[Promotion/_HOME]]
"""
        canon = ensure_frontmatter(
            canon_raw,
            title=note_title,
            family="Promotion",
            note_type="canon",
            status="evergreen",
            tags=["promotion", "canon", rel.split("/")[0].lower()],
            sources=[rel],
        )
        tool_obsidian_put(dest, canon if canon.endswith("\n") else canon + "\n")
        # backlink on source
        if f"[[{dest.replace('.md', '')}]]" not in body and "Promotion/" not in body[-500:]:
            appendix = f"\n\n## Promotion\n\n- Promoted: [[{dest.replace('.md', '')}]]\n"
            try:
                assert_obsidian_writable(rel)
                tool_obsidian_put(rel, body.rstrip() + appendix + "\n")
            except Exception as exc:  # noqa: BLE001
                logging.warning("backlink failed: %s", exc)
        logging.info("promote %s -> %s", rel, dest)
        return {"ok": True, "source": rel, "path": dest, "problems": problems}
    finally:
        lock.release()


def _read_queue(vault: Path) -> str:
    path = queue_path(vault)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _write_queue(vault: Path, body: str, *, locked: bool = False) -> None:
    import os

    from ..file_lock import flock_exclusive

    rel = "Promotion/_queue.md"
    text = body if body.endswith("\n") else body + "\n"
    assert_obsidian_writable(rel)
    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault)

    def _put() -> None:
        tool_obsidian_put(rel, text)

    try:
        if locked:
            _put()
        else:
            with flock_exclusive(queue_path(vault)):
                _put()
    finally:
        if prev is not None:
            os.environ["SECOND_BRAIN_VAULT"] = prev
        else:
            os.environ.pop("SECOND_BRAIN_VAULT", None)


def _ensure_queue_skeleton(vault: Path, *, locked: bool = False) -> str:
    body = _read_queue(vault)
    if body.strip():
        if "## Open" not in body:
            body = body.rstrip() + "\n\n## Open\n"
            _write_queue(vault, body, locked=locked)
        return body
    skeleton = """# Promotion queue

Staging для promote / contradict / refactor. Агенты дописывают сюда кандидатов; человек или `refactor-apply` / `promote-queued` разбирает.

Формат пункта:

```md
## YYYY-MM-DD — promote — Title
- kind: promote
- source: `Family/Note.md`
- reason: …
- status: queued | done | skipped
```

## Open
"""
    _write_queue(vault, skeleton, locked=locked)
    return skeleton


def parse_promote_queued(body: str) -> list[dict[str, Any]]:
    """Return promote blocks with status queued (kind: promote or heading — promote)."""
    items: list[dict[str, Any]] = []
    for m in BLOCK_RE.finditer(body):
        heading = m.group(1).strip()
        block = m.group(2)
        if heading.strip() == "## Open":
            continue
        kind_m = KIND_RE.search(block)
        kind = (kind_m.group(1) if kind_m else "").strip().lower()
        is_promote = kind == "promote" or bool(HEADING_PROMOTE_RE.match(heading))
        if not is_promote:
            continue
        status_m = STATUS_RE.search(block)
        status = (status_m.group(1) if status_m else "").strip().lower()
        if status != "queued":
            continue
        source_m = SOURCE_RE.search(block)
        if not source_m:
            continue
        source = _normalize_rel(source_m.group(1).strip())
        items.append(
            {
                "heading": heading,
                "source": source,
                "start": m.start(),
                "end": m.end(),
                "full": m.group(0),
            }
        )
    return items


def count_promote_queued(vault: Path) -> int:
    return len(parse_promote_queued(_read_queue(vault)))


def _set_block_status(full_block: str, status: str, *, reason: str = "") -> str:
    lines = full_block.rstrip().splitlines()
    out: list[str] = []
    status_set = False
    reason_set = False
    for line in lines:
        if STATUS_RE.match(line):
            out.append(f"- status: {status}")
            status_set = True
            continue
        if reason and re.match(r"(?m)^-\s*reason:\s*", line) and status in ("skipped", "done"):
            # keep existing reason unless we add skip reason as separate field
            out.append(line)
            continue
        out.append(line)
    if not status_set:
        out.append(f"- status: {status}")
    if reason and status == "skipped":
        for i, line in enumerate(out):
            if re.match(r"(?m)^-\s*skip_reason:\s*", line):
                out[i] = f"- skip_reason: {reason}"
                reason_set = True
                break
        if not reason_set:
            out.append(f"- skip_reason: {reason}")
    return "\n".join(out) + "\n"


def run_promote_enqueue(
    vault: Path,
    rel: str,
    *,
    reason: str = "explicit",
    title: str = "",
) -> dict[str, Any]:
    """Append a kind:promote queued block. Does not promote."""
    rel = _normalize_rel(rel)
    if "/" not in rel:
        logging.info(
            "promote-enqueue skip %s: need Family/note.md, not a bare folder name",
            rel,
        )
        return {"ok": False, "enqueued": False, "reason": "bare_folder_not_note", "source": rel}
    _assert_family_source(rel)
    src = vault / rel
    if not src.is_file():
        logging.info("promote-enqueue FileNotFound: %s", rel)
        raise FileNotFoundError(rel)
    body_src = src.read_text(encoding="utf-8", errors="replace")
    m = TITLE_RE.search(body_src)
    note_title = (title or (m.group(1) if m else Path(rel).stem)).strip()
    from ..file_lock import flock_exclusive

    with flock_exclusive(queue_path(vault)):
        body = _ensure_queue_skeleton(vault, locked=True)
        for item in parse_promote_queued(body):
            if item["source"] == rel:
                return {"ok": True, "enqueued": False, "reason": "already_queued", "source": rel}
        day = now_utc()[:10]
        block = (
            f"## {day} — promote — {note_title}\n"
            f"- kind: promote\n"
            f"- source: `{rel}`\n"
            f"- reason: {reason}\n"
            f"- status: queued\n"
        )
        if "## Open" in body:
            new_body = body.rstrip() + "\n\n" + block + "\n"
        else:
            new_body = body.rstrip() + "\n\n## Open\n\n" + block + "\n"
        _write_queue(vault, new_body, locked=True)
    logging.info("promote-enqueue %s", rel)
    return {"ok": True, "enqueued": True, "source": rel, "title": note_title}


def run_promote_queued(
    vault: Path,
    *,
    max_items: int = 3,
    force: bool = False,
    only_sources: list[str] | None = None,
) -> dict[str, Any]:
    """Drain only kind:promote + status:queued. Never touch contradict/graph-lint."""
    from ..file_lock import flock_exclusive

    with flock_exclusive(queue_path(vault)):
        body = _read_queue(vault)
        if not body.strip():
            return {"ok": True, "promoted": 0, "skipped": 0, "items": []}
        candidates = parse_promote_queued(body)
        if only_sources:
            want = {_normalize_rel(s) for s in only_sources if (s or "").strip()}
            candidates = [c for c in candidates if c["source"] in want]
        candidates = candidates[: max(0, max_items)]
        results: list[dict[str, Any]] = []
        promoted = skipped = 0
        # Apply status updates from end to start so offsets stay valid
        new_body = body
        for item in reversed(candidates):
            source = item["source"]
            try:
                out = run_promote(vault, source, force=force)
            except Exception as exc:  # noqa: BLE001
                out = {"ok": False, "error": str(exc), "rel": source}
            if out.get("ok"):
                status = "done"
                reason = ""
                promoted += 1
            else:
                status = "skipped"
                reason = ",".join(out.get("problems") or []) or str(out.get("error") or "failed")
                skipped += 1
            updated_block = _set_block_status(item["full"], status, reason=reason)
            new_body = new_body[: item["start"]] + updated_block + new_body[item["end"] :]
            results.append({"source": source, "status": status, "result": out})
        if candidates:
            _write_queue(vault, new_body, locked=True)
        # results chronological
        results.reverse()
        logging.info("promote-queued promoted=%s skipped=%s", promoted, skipped)
        return {
            "ok": promoted > 0 if candidates else True,
            "promoted": promoted,
            "skipped": skipped,
            "considered": len(candidates),
            "items": results,
        }

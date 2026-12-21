from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config
from .obsidian_format import FRONTMATTER_RE

MEMORY_DIR_REL = "Raw/_machine/memory"
LIMITS = {"memory": 2200, "user": 1400}
FILES = {"memory": "MEMORY.md", "user": "USER.md"}
SEP = "\n§\n"
_PROFILE_SEED_STOP = "## Карта по семействам"


def _path(vault: Path, target: str) -> Path:
    return vault / MEMORY_DIR_REL / FILES[target]


@contextmanager
def _locked(vault: Path) -> Iterator[None]:
    lock = vault / MEMORY_DIR_REL / ".lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _parse(text: str) -> list[str]:
    entries, cur = [], []
    for line in text.splitlines():
        if line.strip() == "§":
            entries.append("\n".join(cur).strip())
            cur = []
        else:
            cur.append(line)
    entries.append("\n".join(cur).strip())
    return [e for e in entries if e]


def _usage(entries: list[str]) -> int:
    return len(SEP.join(entries))


def _write(vault: Path, target: str, entries: list[str]) -> None:
    path = _path(vault, target)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(SEP.join(entries) + "\n" if entries else "", encoding="utf-8")
    os.replace(tmp, path)


def _profile_seed(vault: Path) -> list[str]:
    from .pipelines.user_bio import profile_excerpt

    body = FRONTMATTER_RE.sub("", profile_excerpt(vault, max_chars=20_000), count=1)
    body = body.split(_PROFILE_SEED_STOP, 1)[0]
    entries: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        if _usage([*entries, line]) > LIMITS["user"]:
            break
        entries.append(line)
    return entries


def _load(vault: Path, target: str) -> list[str]:
    path = _path(vault, target)
    return _parse(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else []


def read_entries(vault: Path, target: str) -> list[str]:
    if target == "user" and not _path(vault, target).is_file():
        with _locked(vault):
            if not _path(vault, target).is_file():
                _write(vault, target, _profile_seed(vault))
    return _load(vault, target)


def gauge(target: str, entries: list[str]) -> str:
    used, limit = _usage(entries), LIMITS[target]
    return f"{target.upper()}: {used}/{limit} ({used * 100 // limit}%)"


def snapshot_block(vault: Path | None = None) -> str:
    vault = vault or config.vault_root()
    parts = []
    for target, title in (("memory", "Agent memory (your notes across runs)"), ("user", "User profile")):
        entries = read_entries(vault, target)
        parts.append(f"## {title} [{gauge(target, entries)}]\n" + (SEP.join(entries) if entries else "(empty)"))
    return (
        "# Persistent memory\n"
        "Snapshot taken at run start. Save durable facts (routing rules, user preferences, recurring fixes) "
        "with the `memory` tool; keep entries short and replace stale ones.\n\n" + "\n\n".join(parts)
    )


def apply(vault: Path, action: str, target: str, content: str = "", old_text: str = "") -> str:
    action, target = (action or "").strip().lower(), (target or "memory").strip().lower()
    if target not in LIMITS:
        raise ValueError("target must be memory or user")
    content = content.replace("§", "").strip()
    old_text = (old_text or "").strip()
    read_entries(vault, target)
    with _locked(vault):
        entries = _load(vault, target)
        if action == "add":
            if not content:
                raise ValueError("content is required")
            if content in entries:
                return f"already present; {gauge(target, entries)}"
            new = [*entries, content]
        elif action in {"replace", "remove"}:
            hits = [i for i, e in enumerate(entries) if old_text and old_text in e]
            if len(hits) != 1:
                raise ValueError(f"old_text must match exactly one entry, matched {len(hits)}")
            if action == "replace" and not content:
                raise ValueError("content is required")
            new = list(entries)
            if action == "replace":
                new[hits[0]] = content
            else:
                del new[hits[0]]
        else:
            raise ValueError("action must be add, replace or remove")
        if _usage(new) > LIMITS[target]:
            listing = "\n".join(f"- {e}" for e in entries) or "(empty)"
            raise ValueError(
                f"{target} would exceed {LIMITS[target]} chars ({_usage(new)}); "
                f"replace or remove entries first. Current entries:\n{listing}"
            )
        _write(vault, target, new)
        return f"ok; {gauge(target, new)}"

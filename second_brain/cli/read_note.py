from __future__ import annotations

from pathlib import Path

from ..obsidian_format import _parse_existing_frontmatter, strip_frontmatter
from ..safety import _normalize_vault_rel

_READ_LINE_CAP = 400


def _fm_header_line(text: str) -> str:
    fm = _parse_existing_frontmatter(text)
    if not fm:
        return ""
    parts: list[str] = []
    title = fm.get("title")
    if title:
        parts.append(f"title={title}")
    tags = fm.get("tags")
    if tags:
        if isinstance(tags, list):
            parts.append("tags=" + ", ".join(str(t) for t in tags))
        else:
            parts.append(f"tags={tags}")
    updated = fm.get("updated")
    if updated:
        parts.append(f"updated={updated}")
    return " | ".join(parts)


def close_matches(vault: Path, rel_arg: str, *, limit: int = 5) -> list[str]:
    raw = (rel_arg or "").replace("\\", "/").lstrip("/")
    stem = Path(raw).stem.lower()
    if not stem or len(stem) < 2:
        return []
    hits: list[tuple[int, str]] = []
    for p in vault.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() != ".md":
            continue
        try:
            rel = p.relative_to(vault).as_posix()
        except ValueError:
            continue
        pstem = p.stem.lower()
        if stem not in pstem:
            continue
        rank = 0 if pstem == stem else (1 if pstem.startswith(stem) else 2)
        hits.append((rank, rel))
    hits.sort(key=lambda x: (x[0], len(x[1]), x[1]))
    out: list[str] = []
    for _, rel in hits:
        if rel not in out:
            out.append(rel)
        if len(out) >= limit:
            break
    return out


def resolve_read_file(vault: Path, rel_arg: str) -> Path:
    raw = (rel_arg or "").strip()
    if not raw:
        raise FileNotFoundError(raw)
    if "\x00" in raw:
        raise ValueError("path contains null byte")
    slash = raw.replace("\\", "/")
    if slash.startswith("/") or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()):
        raise ValueError("absolute paths not allowed")
    norm = _normalize_vault_rel(raw)
    path = vault / norm
    if path.is_file():
        return path
    if not raw.replace("\\", "/").rstrip("/").lower().endswith(".md"):
        norm2 = _normalize_vault_rel(raw.rstrip("/") + ".md")
        path2 = vault / norm2
        if path2.is_file():
            return path2
    raise FileNotFoundError(raw)


def read_note_payload(text: str, *, full: bool) -> tuple[str, str, int]:
    fm_line = _fm_header_line(text)
    body = strip_frontmatter(text).strip()
    lines = body.splitlines()
    extra = 0
    if not full and len(lines) > _READ_LINE_CAP:
        extra = len(lines) - _READ_LINE_CAP
        body = "\n".join(lines[:_READ_LINE_CAP])
    return fm_line, body, extra
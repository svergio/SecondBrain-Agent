from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Iterable

import frontmatter

from rag.config import RagConfig
from rag.types import NoteChunk


HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)


def iter_markdown_files(config: RagConfig) -> Iterable[Path]:
    seen: set[Path] = set()
    for root in config.vault_dirs:
        if not root.exists():
            continue
        for candidate in root.rglob("*.md"):
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield candidate


def _title_from_post(path: Path, post: frontmatter.Post) -> str:
    title = post.metadata.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for line in str(post.content).splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def _tags_from_post(post: frontmatter.Post) -> str:
    raw = post.metadata.get("tags", [])
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return ", ".join(str(item).strip() for item in raw if str(item).strip())
    return ""


def _heading_for_offset(content: str, offset: int) -> str:
    headings: list[tuple[int, int, str]] = []
    for match in HEADING_PATTERN.finditer(content):
        headings.append((match.start(), len(match.group(1)), match.group(2).strip()))
    active: list[tuple[int, str]] = []
    for position, level, text in headings:
        if position > offset:
            break
        active = [item for item in active if item[0] < level]
        active.append((level, text))
    return " > ".join(text for _, text in active)


def _window_text(content: str, chunk_size: int, chunk_overlap: int) -> Iterable[tuple[int, str]]:
    clean = content.strip()
    if not clean:
        return
    start = 0
    step = max(1, chunk_size - chunk_overlap)
    while start < len(clean):
        end = min(len(clean), start + chunk_size)
        if end < len(clean):
            boundary = clean.rfind("\n\n", start, end)
            if boundary > start + chunk_size // 2:
                end = boundary
        text = clean[start:end].strip()
        if text:
            yield start, text
        if end >= len(clean):
            break
        start = min(len(clean), start + step)


def chunk_markdown_file(path: Path, config: RagConfig) -> list[NoteChunk]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    post = frontmatter.loads(raw)
    content = str(post.content)
    title = _title_from_post(path, post)
    tags = _tags_from_post(post)
    modified = path.stat().st_mtime
    chunks: list[NoteChunk] = []

    for index, (offset, text) in enumerate(
        _window_text(content, config.chunk_size, config.chunk_overlap)
    ):
        digest = hashlib.sha1(f"{path}|{modified}|{index}|{text[:80]}".encode("utf-8")).hexdigest()
        chunks.append(
            NoteChunk(
                chunk_id=digest,
                text=text,
                source_path=str(path),
                note_title=title,
                headings_path=_heading_for_offset(content, offset),
                tags=tags,
                last_modified=modified,
            )
        )
    return chunks

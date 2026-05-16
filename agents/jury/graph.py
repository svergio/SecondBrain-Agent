from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import frontmatter


WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


@dataclass(frozen=True)
class NoteNode:
    path: Path
    slug: str
    title: str
    body: str
    modified_ts: float
    incoming: tuple[str, ...]
    outgoing: tuple[str, ...]


@dataclass(frozen=True)
class NoteGraph:
    notes: tuple[NoteNode, ...]
    duplicates: dict[str, list[NoteNode]]


def _iter_markdown_files(vault_dirs: Iterable[Path]) -> Iterable[Path]:
    seen: set[Path] = set()
    for root in vault_dirs:
        if not root.exists():
            continue
        for file_path in root.rglob("*.md"):
            resolved = file_path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            path_lower = str(resolved).lower()
            if "\\juryreports\\" in path_lower or "\\archive\\" in path_lower:
                continue
            yield file_path


def _title_from_post(path: Path, post: frontmatter.Post) -> str:
    title = post.metadata.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for line in str(post.content).splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def _normalize_title(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def build_note_graph(vault_dirs: Iterable[Path]) -> NoteGraph:
    raw_nodes: list[tuple[Path, str, str, str, tuple[str, ...]]] = []
    for path in _iter_markdown_files(vault_dirs):
        post = frontmatter.loads(path.read_text(encoding="utf-8", errors="replace"))
        body = str(post.content)
        title = _title_from_post(path, post)
        outgoing = tuple(sorted(set(WIKILINK_PATTERN.findall(body))))
        raw_nodes.append((path, path.stem, title, body, outgoing))

    incoming_map: dict[str, set[str]] = {}
    for _, slug, _, _, outgoing in raw_nodes:
        for target in outgoing:
            incoming_map.setdefault(target, set()).add(slug)

    notes: list[NoteNode] = []
    for path, slug, title, body, outgoing in raw_nodes:
        incoming = tuple(sorted(incoming_map.get(slug, set())))
        notes.append(
            NoteNode(
                path=path,
                slug=slug,
                title=title,
                body=body,
                modified_ts=path.stat().st_mtime,
                incoming=incoming,
                outgoing=outgoing,
            )
        )

    duplicates: dict[str, list[NoteNode]] = {}
    for node in notes:
        key = _normalize_title(node.title)
        duplicates.setdefault(key, []).append(node)
    duplicates = {key: items for key, items in duplicates.items() if len(items) > 1}
    return NoteGraph(notes=tuple(notes), duplicates=duplicates)

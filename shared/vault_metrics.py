from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import frontmatter

from shared.vault_paths import VaultPaths
from shared.workspace import build_vault_paths


WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


@dataclass(frozen=True)
class VaultMetrics:
    note_count: int
    orphan_count: int
    average_links_per_note: float
    duplicate_title_count: int


def iter_vault_notes(paths: VaultPaths | None = None) -> Iterable[Path]:
    vault = paths or build_vault_paths()
    roots = (
        vault.wiki_root,
        vault.mocs_dir,
        vault.projects_dir,
        vault.wiki_system_dir,
        vault.research_dir,
    )
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*.md"):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def _title(path: Path, body: str, metadata: dict[str, object]) -> str:
    title = metadata.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip().lower()
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip().lower()
    return path.stem.lower()


def collect_vault_metrics(paths: VaultPaths | None = None) -> VaultMetrics:
    note_count = 0
    orphan_count = 0
    link_count = 0
    titles: Counter[str] = Counter()

    for path in iter_vault_notes(paths):
        post = frontmatter.loads(path.read_text(encoding="utf-8", errors="replace"))
        body = str(post.content)
        links = WIKILINK_PATTERN.findall(body)
        note_count += 1
        link_count += len(links)
        if not links:
            orphan_count += 1
        titles[_title(path, body, post.metadata)] += 1

    duplicate_title_count = sum(count - 1 for count in titles.values() if count > 1)
    average = link_count / note_count if note_count else 0.0
    return VaultMetrics(
        note_count=note_count,
        orphan_count=orphan_count,
        average_links_per_note=average,
        duplicate_title_count=duplicate_title_count,
    )

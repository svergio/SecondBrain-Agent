from __future__ import annotations

from pathlib import Path

REFERENCE_PREFIXES = ("Raw/docs/", "Raw/books/")
LIBRARY_DIR = "Library"
REFERENCE_GROUP_MAX = 6
REFERENCE_EXCERPT_CHARS = 1500
REFERENCE_H2 = ("## Суть", "## Содержание", "## Применение", "## Источники")
REFERENCE_H3 = ("### Заметки", "### Web")


def norm_rel(rel: str) -> str:
    return (rel or "").replace("\\", "/").lstrip("/")


def is_reference_rel(rel: str) -> bool:
    n = norm_rel(rel)
    return n.endswith(".md") and n.startswith(REFERENCE_PREFIXES)


def source_kind(rel: str) -> str:
    return "reference" if is_reference_rel(rel) else "chat"


def library_rel(raw_rel: str) -> str:
    n = norm_rel(raw_rel)
    if not is_reference_rel(n):
        raise ValueError(n)
    return f"{LIBRARY_DIR}/{n[len('Raw/'):]}"


def iter_reference_files(vault: Path) -> list[Path]:
    out: list[Path] = []
    for prefix in ("Raw/docs", "Raw/books"):
        root = vault / prefix
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            if path.is_file() and not path.name.startswith("_"):
                out.append(path)
    return out


def remaining_reference_count(vault: Path) -> int:
    return len(iter_reference_files(vault))


def reference_headings_block() -> str:
    return "\n".join([*REFERENCE_H2, *REFERENCE_H3])

from __future__ import annotations

from pathlib import Path

JUNK_WIKI_EXACT: frozenset[str] = frozenset(
    {
        "ссылки",
        "overlay",
        "network",
        "smb",
        "vpn",
        "raw/_home",
        "raw/_index",
        "raw/_topics",
    }
)

JUNK_WIKI_LEAVES: frozenset[str] = frozenset(
    {
        "desktop",
        "interactive",
        "home page",
        "language",
        "protocol",
        "taskboard",
        "performance",
        "оптимизация",
        "context",
        "windows",
    }
)


def wiki_leaf(path: str) -> str:
    stem = (path or "").replace("\\", "/").strip().lstrip("/")
    if stem.endswith(".md"):
        stem = stem[:-3]
    return Path(stem).name.lower().strip()


def is_unlinkable_path(low: str) -> bool:
    # Raw sources are deleted after curation and machine/Важно paths are not notes: links there dangle.
    return low.startswith("raw/") or "/_machine/" in f"/{low}/" or low.startswith("важно/")


def is_junk_wiki_path(path: str) -> bool:
    """True for weak/invented wiki targets (required_links + sanitize share this)."""
    stem = (path or "").replace("\\", "/").strip().lstrip("/")
    if stem.endswith(".md"):
        stem = stem[:-3]
    low = stem.lower()
    if not low:
        return True
    if low in JUNK_WIKI_EXACT or is_unlinkable_path(low):
        return True
    leaf = wiki_leaf(stem)
    if leaf in JUNK_WIKI_LEAVES:
        return True
    if len(leaf) <= 2:
        return True
    return False


def filter_required_links(links: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in links or []:
        rel = str(raw or "").strip().replace("\\", "/")
        if not rel:
            continue
        if is_junk_wiki_path(rel):
            continue
        if rel not in out:
            out.append(rel)
    return out

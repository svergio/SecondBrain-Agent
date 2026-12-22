"""Mem0-style ADD / UPDATE / NOOP decision for family cards, without an LLM call."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import config
from .obsidian_format import _parse_existing_frontmatter
from .safety import is_protected_vault_rel
from .source_kind import LIBRARY_DIR, is_reference_rel, library_rel, norm_rel

Action = Literal["ADD", "UPDATE", "NOOP"]

UPDATE_THRESHOLD = 0.75
SIMILAR_THRESHOLD = 0.4
_TOKEN_RE = re.compile(r"[0-9a-zа-я]+")
_CYRILLIC_RE = re.compile(r"[а-я]")
_SKIP_PARTS = {"archive", "Raw", "Wiki"}
_STOPWORDS = frozenset(
    "из за на по для от до не об при про без под над через или как что это "
    "and the of for to in on with by vs".split()
)


@dataclass(frozen=True)
class Card:
    rel: str
    title: str
    aliases: tuple[str, ...]
    source_keys: frozenset[str]

    @property
    def family(self) -> str:
        return self.rel.split("/", 1)[0]


@dataclass(frozen=True)
class Resolution:
    action: Action
    rel: str = ""
    title: str = ""
    score: float = 0.0
    similar: tuple[str, ...] = ()


def title_tokens(title: str) -> frozenset[str]:
    text = (title or "").casefold().replace("ё", "е")
    out: set[str] = set()
    for tok in _TOKEN_RE.findall(text):
        if len(tok) < 2 or tok in _STOPWORDS:
            continue
        if _CYRILLIC_RE.search(tok) and len(tok) >= 5:
            tok = tok[:-2] if len(tok) >= 7 else tok[:-1]
        out.add(tok)
    return frozenset(out)


def title_similarity(a: str, b: str) -> float:
    ta, tb = title_tokens(a), title_tokens(b)
    if not ta or not tb:
        return 0.0
    shared = len(ta & tb)
    jaccard = shared / len(ta | tb)
    # Full containment catches "X" vs "X- details"; needs 3+ tokens so short generic titles stay apart.
    contained = 1.0 if shared == min(len(ta), len(tb)) >= 3 else 0.0
    return max(jaccard, contained)


def source_key(source: str) -> str:
    ref = norm_rel(source.strip().strip("[]\"'").split("|", 1)[0]).removesuffix(".md")
    if is_reference_rel(ref + ".md"):
        return library_rel(ref + ".md")[:-3]
    # Reference pages share names like README, so they keep their Library path; chats are unique by stem.
    return ref if ref.startswith(f"{LIBRARY_DIR}/") else Path(ref).stem


def load_cards(vault: Path) -> list[Card]:
    cards: list[Card] = []
    for fam in config.vault_families():
        root = vault / fam
        if fam == "Wiki" or not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            rel = path.relative_to(vault).as_posix()
            if path.name.startswith(("_", ".")) or _SKIP_PARTS & set(rel.split("/")[:-1]):
                continue
            if is_protected_vault_rel(rel):
                continue
            try:
                head = path.read_text(encoding="utf-8", errors="replace")[:4000]
            except OSError:
                continue
            fm = _parse_existing_frontmatter(head)
            cards.append(
                Card(
                    rel=rel,
                    title=str(fm.get("title") or path.stem),
                    aliases=tuple(str(a) for a in fm.get("aliases") or () if "[[" not in str(a)),
                    source_keys=frozenset(source_key(str(s)) for s in fm.get("sources") or ()),
                )
            )
    return cards


def card_score(card: Card, title: str, slug: str) -> float:
    names = (card.title, Path(card.rel).stem, *card.aliases)
    if any(n.casefold() == slug.casefold() or n.casefold() == title.casefold() for n in names):
        return 1.0
    return max(title_similarity(title, n) for n in names)


def resolve_card(cards: list[Card], title: str, slug: str, rels: list[str]) -> Resolution:
    keys = {source_key(r) for r in rels}
    cited = max(cards, key=lambda c: len(keys & c.source_keys), default=None)
    if cited is not None and keys & cited.source_keys:
        action: Action = "NOOP" if keys <= cited.source_keys else "UPDATE"
        return Resolution(action, rel=cited.rel, title=cited.title, score=1.0)
    scored = sorted(((card_score(c, title, slug), c) for c in cards), key=lambda t: -t[0])
    similar = tuple(c.rel for s, c in scored[:4] if SIMILAR_THRESHOLD <= s < UPDATE_THRESHOLD)[:3]
    if not scored or scored[0][0] < UPDATE_THRESHOLD:
        return Resolution("ADD", similar=similar)
    score, card = scored[0]
    action = "NOOP" if keys and keys <= card.source_keys else "UPDATE"
    return Resolution(action, rel=card.rel, title=card.title, score=round(score, 3), similar=similar)

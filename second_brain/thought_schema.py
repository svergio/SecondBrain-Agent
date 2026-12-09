"""Checks for a full thought document before it is written."""

from __future__ import annotations

import re
from typing import Any

from . import config
from .obsidian_format import parse_wikilink, strip_frontmatter
from .thought_parse import URL_RE
from .wiki_junk import JUNK_WIKI_EXACT, JUNK_WIKI_LEAVES, is_junk_wiki_path


def _thought_headings(lang: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return config.required_thought_headings(lang)


# Default ru snapshot for importers/tests.
REQUIRED_H2, REQUIRED_H3 = _thought_headings("ru")

# Prompt template lines that local models copy into the note body.
PROMPT_LEAK_MARKERS: tuple[str, ...] = (
    "Бриф на конец чата",
    "Куски кода из чата вставь",
    "Смысловый заголовок",
    "Ссылки на заметки vault/Wiki из досье",
    "Только адреса из досье",
    "Не пиши в Важно/",
    "Не требуй и не выдумывай ссылку на `Raw/",
    "Запросы поиска не выдумывай",
    "Короткая лента ходов и противоречия, не второй транскрипт",
    "Собранное исследование: варианты, почему один выиграл",
    "Ответ сразу. Если чат не сошёлся",
    "если досье говорит keep-existing",
    "документ нужен только как черновик для проверки",
)

PLACEHOLDER_H1_RE = re.compile(r"^#\s*Смысловый заголовок\s*$", re.MULTILINE | re.IGNORECASE)
EMPTY_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*\)")
WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")

# Family / wiki roots that count as real vault paths.
_GOOD_WIKI_PREFIXES: tuple[str, ...] = (
    "Wiki/",
    "AI/",
    "AI-Lab/",
    "Homelab/",
    "Work-Dev/",
    "Analytics/",
    "Companies/",
    "Job/",
    "Screen/",
    "Entertainment/",
    "Creative/",
    "Startups/",
    "Life/",
    "Ideas/",
    "Pet-Projects/",
)

_JUNK_WIKI_EXACT = JUNK_WIKI_EXACT
_JUNK_WIKI_LEAVES = JUNK_WIKI_LEAVES

MAX_JUNK_WIKI = 2


def _section(text: str, heading: str) -> str:
    pattern = re.compile(rf"^{re.escape(heading)}\s*$", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return ""
    rest = text[match.end() :]
    nxt = re.search(r"\n## ", rest)
    if nxt:
        rest = rest[: nxt.start()]
    return rest.strip()


def _norm_url(url: str) -> str:
    url = url.rstrip(".,;:")
    if url.endswith("/") and url.count("/") > 2:
        url = url[:-1]
    return url


def _wiki_target_stem(raw: str) -> str:
    target, _alias, _heading = parse_wikilink(raw)
    return target.replace("\\", "/")


def is_junk_wiki_link(raw: str) -> bool:
    """True for invented/bare wiki links that are not real vault paths."""
    stem = _wiki_target_stem(raw)
    if not stem:
        return True
    low = stem.lower()
    if low in _JUNK_WIKI_EXACT:
        return True
    # Raw hub links and machine paths must never land in finished thoughts.
    if low.startswith("raw/") or "/_machine/" in f"/{low}/" or low.startswith("важно/"):
        return True
    if any(stem.startswith(p) or low.startswith(p.lower()) for p in _GOOD_WIKI_PREFIXES):
        # Still junk: one-letter / tiny Wiki/Terms/T-style noise under Wiki/
        leaf = stem.rsplit("/", 1)[-1]
        leaf_low = leaf.lower().removesuffix(".md").strip()
        if len(leaf_low) <= 2:
            return True
        if leaf_low.startswith("grok-") and len(leaf_low) < 12:
            return True
        if leaf_low in _JUNK_WIKI_LEAVES:
            return True
        return False
    # No folder prefix → invented bare link like [[overlay]] / [[SMB.md]]
    if "/" not in stem:
        return True
    return True


def prompt_leak_hits(text: str) -> list[str]:
    body = text or ""
    hits: list[str] = []
    if PLACEHOLDER_H1_RE.search(body):
        hits.append("placeholder_h1")
    for marker in PROMPT_LEAK_MARKERS:
        if marker not in body:
            continue
        if marker == "Смысловый заголовок":
            if "placeholder_h1" not in hits:
                hits.append("prompt_leak:Смысловый заголовок")
            continue
        hits.append(f"prompt_leak:{marker[:48]}")
    return hits


def verify_thought_markdown(
    text: str,
    *,
    code_blocks: list[str],
    allowed_urls: list[str],
    required_links: list[str],
    max_junk_wiki: int = MAX_JUNK_WIKI,
    lang: str | None = None,
) -> list[str]:
    problems: list[str] = []
    body = strip_frontmatter((text or "").strip()).strip()
    if not body:
        return ["empty"]
    h2, h3 = _thought_headings(lang)
    labels = config.thought_locale_labels(lang)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if not re.match(r"^#\s+\S", first) or first.startswith("##"):
        problems.append("missing_h1")
    problems.extend(prompt_leak_hits(body))
    if EMPTY_MD_LINK_RE.search(body):
        problems.append("empty_markdown_link")
    junk_links = [m.group(1) for m in WIKI_LINK_RE.finditer(body) if is_junk_wiki_link(m.group(1))]
    if len(junk_links) > max_junk_wiki:
        sample = ", ".join(junk_links[:6])
        problems.append(f"junk_wiki:{len(junk_links)}>{max_junk_wiki}:{sample}")
    for heading in h2:
        if heading not in lines:
            problems.append(f"missing:{heading}")
        elif len(_section(body, heading)) < 40:
            problems.append(f"thin:{heading}")
    sources = _section(body, labels["sources_h2"])
    for heading in h3:
        if heading not in sources and heading not in body:
            problems.append(f"missing:{heading}")
    if re.search(r"<grok:render\b", body, re.IGNORECASE):
        problems.append("grok_render")
    allowed = {_norm_url(u) for u in allowed_urls}
    for url in URL_RE.findall(body):
        if _norm_url(url) not in allowed:
            problems.append(f"url_not_in_source:{_norm_url(url)}")
    for block in code_blocks:
        needle = block.strip("\n")
        if needle and needle not in body:
            problems.append("missing_code_block")
            break
    for rel in required_links:
        stem = rel[:-3] if rel.endswith(".md") else rel
        if is_junk_wiki_path(stem) or is_junk_wiki_path(rel):
            continue
        if stem not in body and rel not in body:
            problems.append(f"missing_link:{rel}")
    return problems


def is_thin_intake(text: str) -> bool:
    body = text or ""
    return ("## Кратко" in body and "## Суть" in body) or (
        "## Summary" in body and "## Substance" in body
    )


def is_full_thought(text: str, *, lang: str | None = None) -> bool:
    body = text or ""
    labels = config.thought_locale_labels(lang)
    return labels["task_h2"] in body and labels["analysis_h2"] in body

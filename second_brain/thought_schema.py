"""Checks for a full thought document before it is written."""

from __future__ import annotations

import re
from typing import Any

from . import config
from .obsidian_format import FRONTMATTER_RE, h1_lines, parse_wikilink, strip_frontmatter
from .thought_parse import URL_RE
from .wiki_junk import JUNK_WIKI_EXACT, JUNK_WIKI_LEAVES, is_junk_wiki_path, is_unlinkable_path

_SECTION_PLACEHOLDER = "(черновик секции — заполнить содержанием из исходного Raw.)"

# Progress reports an agent writes when it runs out of steps instead of the document.
AGENT_STATUS_MARKERS: tuple[str, ...] = (
    "лимит шагов",
    "максимум шагов",
    "шагов исчерпан",
    "## Статус задачи",
    "## Промежуточная сводка",
    "итоговая заметка ещё не записана",
    "Продолжите запрос",
    "Готов выдать полный текст",
    "Не выполнено (осталось)",
    "MAXIMUM STEPS REACHED",
    "maximum number of steps",
    "List any remaining tasks",
)


def _thought_headings(lang: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return config.required_thought_headings(lang)


def _headings_for(kind: str | None, lang: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if kind == "reference":
        from .source_kind import REFERENCE_H2, REFERENCE_H3

        return REFERENCE_H2, REFERENCE_H3
    return _thought_headings(lang)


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
    "Do NOT copy this instruction text",
    "exhaustive, unabridged",
    "Final answer: ONLY the markdown",
    "You are the MoE synthesis author",
    "Text inside <data>",
    "ZERO artificial numeric caps",
)

PLACEHOLDER_H1_RE = re.compile(r"^#\s*Смысловый заголовок\s*$", re.MULTILINE | re.IGNORECASE)
EMPTY_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*\)")
WIKI_LINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")

# Legacy English prefixes kept as soft allowlist; prefer config.vault_families() at runtime.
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
    "Promotion/",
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


def _family_wiki_prefixes() -> tuple[str, ...]:
    dyn = tuple(f"{fam}/" for fam in config.vault_families() if fam)
    return tuple(dict.fromkeys([*dyn, *_GOOD_WIKI_PREFIXES, "Wiki/", "Library/"]))


def is_junk_wiki_link(raw: str) -> bool:
    """True for invented/bare wiki links that are not real vault paths."""
    stem = _wiki_target_stem(raw)
    if not stem:
        return True
    low = stem.lower()
    if low in _JUNK_WIKI_EXACT:
        return True
    if is_unlinkable_path(low):
        return True
    if stem.startswith("Экспорты чатов/") and len(stem) > len("Экспорты чатов/"):
        return False
    prefixes = _family_wiki_prefixes()
    if any(stem.startswith(p) or low.startswith(p.lower()) for p in prefixes):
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


def agent_status_hits(text: str) -> list[str]:
    low = (text or "").casefold()
    return [m for m in AGENT_STATUS_MARKERS if m.casefold() in low]


def placeholder_count(text: str) -> int:
    return (text or "").count(_SECTION_PLACEHOLDER)


def ensure_thought_scaffold(
    text: str, *, title: str = "", lang: str | None = None, kind: str | None = None
) -> str:
    """Idempotent: ensure H1 + required H2/H3 with non-thin placeholders."""
    raw = (text or "").lstrip("\ufeff")
    fm = ""
    body = raw
    m = FRONTMATTER_RE.match(raw)
    if m:
        fm = raw[: m.end()]
        body = raw[m.end() :].lstrip("\n")

    h2, h3 = _headings_for(kind, lang)
    labels = config.thought_locale_labels(lang)
    title_clean = (title or "").strip() or "Заметка"
    if title_clean.casefold() == "смысловый заголовок":
        title_clean = "Заметка"

    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    has_h1 = bool(re.match(r"^#\s+\S", first)) and not first.startswith("##")
    if not has_h1:
        body = f"# {title_clean}\n\n{body.lstrip()}"

    for heading in h2:
        line_set = {ln.strip() for ln in body.splitlines() if ln.strip()}
        if heading not in line_set:
            body = body.rstrip() + f"\n\n{heading}\n\n{_SECTION_PLACEHOLDER}\n"
            continue
        if len(_section(body, heading)) >= 40:
            continue
        pat = re.compile(rf"(^{re.escape(heading)}\s*\n)", re.MULTILINE)
        body, n = pat.subn(rf"\1\n{_SECTION_PLACEHOLDER}\n", body, count=1)
        if n == 0:
            body = body.rstrip() + f"\n\n{heading}\n\n{_SECTION_PLACEHOLDER}\n"

    sources_h2 = labels["sources_h2"]
    sources = _section(body, sources_h2)
    body_lines = {ln.strip() for ln in body.splitlines() if ln.strip()}
    sources_lines = {ln.strip() for ln in sources.splitlines() if ln.strip()}
    missing_h3 = [h for h in h3 if h not in sources_lines and h not in body_lines]
    if missing_h3:
        block = "\n".join(f"{h}\n\n{_SECTION_PLACEHOLDER}\n" for h in missing_h3)
        if sources_h2 in body_lines:
            # Append under Источники before next sibling H2 (none after last).
            pat = re.compile(rf"(^{re.escape(sources_h2)}\s*\n)", re.MULTILINE)
            body, n = pat.subn(rf"\1\n{block}", body, count=1)
            if n == 0:
                body = body.rstrip() + f"\n\n{sources_h2}\n\n{block}"
        else:
            body = body.rstrip() + f"\n\n{sources_h2}\n\n{block}"

    out = ((fm + ("\n" if fm and not fm.endswith("\n") else "")) + body.lstrip("\n")).rstrip() + "\n"
    return out


def verify_thought_markdown(
    text: str,
    *,
    code_blocks: list[str],
    allowed_urls: list[str],
    required_links: list[str],
    max_junk_wiki: int = MAX_JUNK_WIKI,
    lang: str | None = None,
    kind: str | None = None,
) -> list[str]:
    problems: list[str] = []
    body = strip_frontmatter((text or "").strip()).strip()
    if not body:
        return ["empty"]
    h2, h3 = _headings_for(kind, lang)
    labels = config.thought_locale_labels(lang)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if not re.match(r"^#\s+\S", first) or first.startswith("##"):
        problems.append("missing_h1")
    elif [s for _, s in h1_lines(body)].count(first) > 1:
        problems.append("duplicate_document")
    problems.extend(prompt_leak_hits(body))
    if EMPTY_MD_LINK_RE.search(body):
        problems.append("empty_markdown_link")
    junk_links = [m.group(1) for m in WIKI_LINK_RE.finditer(body) if is_junk_wiki_link(m.group(1))]
    if len(junk_links) > max_junk_wiki:
        sample = ", ".join(junk_links[:6])
        problems.append(f"junk_wiki:{len(junk_links)}>{max_junk_wiki}:{sample}")
    if agent_status_hits(body):
        problems.append("agent_status_report")
    placeholders = placeholder_count(body)
    if placeholders:
        problems.append(f"placeholder_sections:{placeholders}")
    for heading in h2:
        if heading not in lines:
            problems.append(f"missing:{heading}")
        elif len(_section(body, heading).replace(_SECTION_PLACEHOLDER, "").strip()) < 40:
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

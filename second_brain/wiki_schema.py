from __future__ import annotations

import re

from .obsidian_format import strip_frontmatter

REQUIRED_HEADINGS: dict[str, list[str]] = {
    "technology": [
        "## Что это",
        "## Зачем встречается во втором мозге",
        "## Как скачать / поставить",
        "## Как использовать",
        "## Ограничения и частые ловушки",
        "## Связанные заметки",
        "## Источники",
    ],
    "concept": [
        "## Что это за класс/жанр/абстракция",
        "## Признаки и границы",
        "## Зачем встречается во втором мозге",
        "## Типичные соседние понятия",
        "## Связанные заметки",
        "## Источники",
    ],
    "term": [
        "## Определение",
        "## Контекст во втором мозге",
        "## Как отличить от соседних терминов",
        "## Где применяется",
        "## Связанные заметки",
        "## Источники",
    ],
}


def required_headings(kind: str) -> list[str]:
    return list(REQUIRED_HEADINGS.get(kind, REQUIRED_HEADINGS["term"]))


def verify_wiki_markdown(kind: str, name: str, content: str) -> list[str]:
    """Return list of schema problems (empty = ok)."""
    problems: list[str] = []
    text = content or ""
    # strip optional http=200 prefix from obsidian_get
    if text.startswith("http="):
        text = text.split("\n", 1)[-1]
    # strip optional audit HTML comment + YAML frontmatter before checking H1
    body = re.sub(r"<!--\s*second-brain-audit:[^>]*-->\s*", "", text)
    body = strip_frontmatter(body).strip()
    if not body.startswith("#"):
        problems.append("missing_h1")
    elif name and name.casefold() not in body.splitlines()[0].casefold():
        # soft check — title may be slug-normalized
        pass
    for heading in required_headings(kind):
        if not re.search(rf"^##\s+{re.escape(heading.lstrip('#').strip())}\s*$", text, re.MULTILINE):
            # also accept exact heading line
            if heading not in text:
                problems.append(f"missing:{heading}")
    if "## Источники" in text and "### Vault" not in text and "### Web" not in text:
        problems.append("missing:Источники subsections")
    # reject garbage like "## kind" / "## name" meta dumps
    bad_meta = ("## kind", "## name", "## aliases", "## domain_hint", "## why_seen")
    if any(b in text for b in bad_meta):
        problems.append("looks_like_raw_item_dump")
    if len(text.strip()) < 120:
        problems.append("too_short")
    return problems

from __future__ import annotations

import re

from . import config
from .obsidian_format import strip_frontmatter


def required_headings(kind: str, lang: str | None = None) -> list[str]:
    return config.required_wiki_headings(kind, lang)


# Backward-compatible snapshot of default (ru) headings for importers/tests.
REQUIRED_HEADINGS: dict[str, list[str]] = {
    "technology": required_headings("technology", "ru"),
    "concept": required_headings("concept", "ru"),
    "term": required_headings("term", "ru"),
}


def verify_wiki_markdown(kind: str, name: str, content: str, *, lang: str | None = None) -> list[str]:
    """Return list of schema problems (empty = ok)."""
    problems: list[str] = []
    text = content or ""
    labels = config.wiki_locale_labels(lang)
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
    for heading in required_headings(kind, lang):
        if not re.search(rf"^##\s+{re.escape(heading.lstrip('#').strip())}\s*$", text, re.MULTILINE):
            # also accept exact heading line
            if heading not in text:
                problems.append(f"missing:{heading}")
    sources_h2 = labels["sources_h2"]
    vault_h3 = labels["sources_vault"]
    web_h3 = labels["sources_web"]
    if sources_h2 in text and vault_h3 not in text and web_h3 not in text:
        problems.append("missing:sources subsections")
    # reject garbage like "## kind" / "## name" meta dumps
    bad_meta = ("## kind", "## name", "## aliases", "## domain_hint", "## why_seen")
    if any(b in text for b in bad_meta):
        problems.append("looks_like_raw_item_dump")
    if len(text.strip()) < 120:
        problems.append("too_short")
    return problems

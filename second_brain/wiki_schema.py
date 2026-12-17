from __future__ import annotations

import re
from dataclasses import dataclass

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


# Agent progress reports saved as the page (mentions headings in backticks, asks for confirmation).
AGENT_REPORT_RE = re.compile(
    r"(?im)^(?:#{1,3}\s*)?(?:"
    r"summary of work completed|remaining tasks|not yet completed|next steps|"
    r"please confirm|i (?:have )?completed the|i(?:'ll| will) (?:now )?(?:produce|write|synthesi[sz]e)|"
    r"here(?:'s| is) what (?:i|was)|"
    r"web dossier \(inkling\)|vault context verified"
    r")\b"
)


def _has_heading_line(text: str, heading: str) -> bool:
    wanted = (heading or "").strip()
    if not wanted:
        return True
    level = len(wanted) - len(wanted.lstrip("#"))
    label = wanted.lstrip("#").strip()
    prefix = "#" * level if level else "#{1,6}"
    return bool(
        re.search(rf"(?m)^{prefix}\s+{re.escape(label)}\s*$", text or "")
    )


def agent_report_hits(body: str) -> list[str]:
    hits: list[str] = []
    m = AGENT_REPORT_RE.search(body or "")
    if m:
        hits.append(f"agent_report:{m.group(0).strip()[:40].lower()}")
    return hits


@dataclass(frozen=True)
class Provenance:
    total_claims: int
    cited_claims: int

    @property
    def ratio(self) -> float:
        if self.total_claims == 0:
            return 1.0
        return self.cited_claims / self.total_claims


MIN_CLAIM_WORDS = 4
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_CALLOUT_RE = re.compile(r"^\[![\w-]+\][+-]?\s*")
_CITATION_RE = re.compile(r"\[\[[^\]]+\]\]|https?://\S+|\[\^?\d+\]")


def _sources_labels(lang: str | None) -> set[str]:
    langs = {lang, "ru", "en"} if lang else {None, "ru", "en"}
    labels: set[str] = set()
    for code in langs:
        raw = config.wiki_locale_labels(code)["sources_h2"]
        labels.add(raw.lstrip("#").strip().casefold())
    return labels


def _claim_units(md: str, lang: str | None) -> list[str]:
    text = _HTML_COMMENT_RE.sub("", strip_frontmatter(md or ""))
    sources = _sources_labels(lang)
    units: list[str] = []
    current: list[str] = []
    in_fence = False
    skip_level = 0
    in_bullet = False

    def flush() -> None:
        nonlocal in_bullet
        in_bullet = False
        if current:
            units.append(" ".join(current))
            current.clear()

    for line in text.splitlines():
        if _FENCE_RE.match(line):
            flush()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            if skip_level and level <= skip_level:
                skip_level = 0
            if not skip_level and heading.group(2).strip().casefold() in sources:
                skip_level = level
            continue
        if skip_level:
            continue
        stripped = line.strip()
        if not stripped or _TABLE_SEP_RE.match(line):
            flush()
            continue
        if stripped.startswith(">"):
            stripped = _CALLOUT_RE.sub("", stripped.lstrip("> ").strip())
            if not stripped:
                continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            flush()
            current.append(bullet.group(1).strip())
            in_bullet = True
        else:
            if in_bullet and line[:1] not in (" ", "\t"):
                flush()
            current.append(stripped)
    flush()
    return units


def provenance_report(md: str, *, lang: str | None = None) -> Provenance:
    claims = [u for u in _claim_units(md, lang) if len(u.replace("|", " ").split()) >= MIN_CLAIM_WORDS]
    cited = sum(1 for c in claims if _CITATION_RE.search(c))
    return Provenance(total_claims=len(claims), cited_claims=cited)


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
        if not _has_heading_line(text, heading):
            problems.append(f"missing:{heading}")
    sources_h2 = labels["sources_h2"]
    vault_h3 = labels["sources_vault"]
    web_h3 = labels["sources_web"]
    if _has_heading_line(text, sources_h2) and not (
        _has_heading_line(text, vault_h3) or _has_heading_line(text, web_h3)
    ):
        problems.append("missing:sources subsections")
    problems.extend(agent_report_hits(body))
    # reject garbage like "## kind" / "## name" meta dumps
    bad_meta = ("## kind", "## name", "## aliases", "## domain_hint", "## why_seen")
    if any(b in text for b in bad_meta):
        problems.append("looks_like_raw_item_dump")
    if len(text.strip()) < 120:
        problems.append("too_short")
    return problems

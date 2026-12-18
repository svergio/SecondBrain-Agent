"""Link research/verify agent for wiki drafts.

Local heuristics always on. Optional TypeSafe Decisions (Score/Noul) rates whether
each URL is a real/relevant source for the page topic — not a third-party
jev-second-brain product.
"""

from __future__ import annotations

import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from . import decisions_client

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s\]\)>`\"']+")

# Hard junk — never accept in wiki pages
LOCAL_BAD_PATTERNS = (
    r"example\.com",
    r"example\.org",
    r"example\.net",
    r"your-username",
    r"your-repo",
    r"your_repo",
    r"placeholder",
    r"replace\.me",
    r"xxx\.",
    r"localhost",
    r"127\.0\.0\.1",
    r"0\.0\.0\.0",
    r"raw\.githubusercontent\.com/.*/Raw/",  # vault path smuggled as github raw
)

# Known SEO / wrong-product mirrors we've already seen pollute SearXNG
SUSPECT_HOST_HINTS = (
    "fast-api.org",  # not FastAPI (tiangolo)
    "us500.com",
    "bestfirms.org",
)

# Topic token → hosts that are almost never the real product when topic is X
TOPIC_HOST_BLOCKLIST: dict[str, tuple[str, ...]] = {
    "fastapi": ("fast-api.org",),
    "edge mask": ("learn.microsoft.com", "microsoft-edge", "doc.mask-app.com"),
}


def filter_web_snippets(name: str, web: str) -> str:
    """Drop obviously junk lines from SearXNG blob before drafting."""
    if not web:
        return web
    out_lines: list[str] = []
    for line in web.splitlines():
        urls = extract_urls(line)
        if not urls:
            out_lines.append(line)
            continue
        if any(local_url_problems(u) for u in urls):
            continue
        if any(topic_url_mismatch(name, u) for u in urls):
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def topic_url_mismatch(name: str, url: str) -> bool:
    low_name = (name or "").casefold().strip()
    host = (urlparse(url).hostname or "").casefold()
    path = (urlparse(url).path or "").casefold()
    for topic, hosts in TOPIC_HOST_BLOCKLIST.items():
        if topic in low_name:
            for h in hosts:
                if host == h or host.endswith("." + h) or h in host or h in path:
                    return True
    # microsoft edge docs for "edge mask"
    if "edge mask" in low_name and "microsoft-edge" in path:
        return True
    return False

SCORE_LEVELS = [
    "Junk / placeholder / unrelated spam or wrong product",
    "Weak or dubious (SEO mirror, login wall, vague aggregator)",
    "Plausible docs/wiki/github for this topic",
    "Strong official or primary documentation source",
]


def link_verify_enabled() -> bool:
    """Local verify always conceptually on; this gates HTTP + Decisions depth."""
    return os.environ.get("LINK_VERIFY", "1").strip().lower() not in {"0", "false", "off", "no"}


def http_check_enabled() -> bool:
    return os.environ.get("LINK_HTTP_CHECK", "0").strip().lower() in {"1", "true", "yes", "on"}


def decisions_link_enabled() -> bool:
    """Decisions URL research uses same key as quality gate, optional separate flag."""
    if os.environ.get("DECISIONS_LINK_VERIFY", "").strip().lower() in {"0", "false", "off", "no"}:
        return False
    if os.environ.get("DECISIONS_LINK_VERIFY", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return decisions_client.decisions_enabled()


def extract_urls(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;:)")
        # strip trailing markdown punctuation
        url = url.rstrip('"')
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def local_url_problems(url: str, *, name: str = "") -> list[str]:
    low = url.casefold()
    problems: list[str] = []
    for pat in LOCAL_BAD_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            problems.append(f"local_bad:{pat}")
    host = (urlparse(url).hostname or "").casefold()
    for h in SUSPECT_HOST_HINTS:
        if host == h or host.endswith("." + h):
            problems.append(f"suspect_host:{h}")
    if name and topic_url_mismatch(name, url):
        problems.append("topic_mismatch")
    return problems


def http_probe(url: str, *, timeout: float = 4.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "second_brain-link_verify/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            return {"ok": 200 <= int(code) < 400, "status": int(code)}
    except urllib.error.HTTPError as exc:
        # some hosts reject HEAD — try GET range lightly
        if exc.code in {405, 403, 401}:
            return {"ok": True, "status": exc.code, "soft": True}
        return {"ok": False, "status": exc.code, "error": str(exc.reason)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": None, "error": str(exc)[:200]}


def decisions_filter_searx_snippets(
    topic: str,
    snippets_text: str,
    *,
    force: bool = False,
) -> str:
    """Drop SEO/wrong-product SearXNG lines via Decisions before fetch/scrape."""
    text = snippets_text or ""
    if not text.strip():
        return text
    if not decisions_link_enabled() and not force:
        return filter_web_snippets(topic, text)
    # Inline Decisions only if openjev already loaded — never cold-start during plan/inkling.
    if not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
        return filter_web_snippets(topic, text)

    # Split into result blocks (lines starting with "- ").
    blocks: list[str] = []
    cur: list[str] = []
    for line in text.splitlines():
        if line.startswith("- ") and cur:
            blocks.append("\n".join(cur))
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append("\n".join(cur))
    if not blocks:
        return filter_web_snippets(topic, text)

    blocks = blocks[:10]
    state_lines = [f"Topic: {topic!r}", "Search result snippets:"]
    for i, block in enumerate(blocks):
        state_lines.append(f"[{i}]\n{block[:500]}")
    state = "\n".join(state_lines)
    questions: dict[str, Any] = {}
    for i, _b in enumerate(blocks):
        questions[f"s{i}"] = {
            "type": "choice",
            "instructions": f"Best label for search result [{i}] relative to topic {topic!r}:",
            "criteria": {
                "keep": "On-topic official/docs/reference worth fetching",
                "weak": "Possibly related but low quality",
                "wrong": "Wrong product or misleading SEO",
                "junk": "Spam/placeholder/irrelevant",
            },
        }
    try:
        resp = decisions_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        log.warning("decisions_filter_searx_snippets failed: %s", exc)
        return filter_web_snippets(topic, text)
    if resp.get("disabled"):
        return filter_web_snippets(topic, text)
    answers = resp.get("answers") or {}
    kept: list[str] = []
    for i, block in enumerate(blocks):
        label = str((answers.get(f"s{i}") or {}).get("choice") or "keep")
        if label in {"wrong", "junk"}:
            continue
        kept.append(block)
    if not kept:
        return filter_web_snippets(topic, text)
    return "\n".join(kept)


def decisions_rate_urls(*, name: str, kind: str, urls: list[str], web_snippets: str = "") -> dict[str, Any]:
    if not urls:
        return {"disabled": False, "ratings": {}, "bad": []}
    if not decisions_link_enabled():
        return {"disabled": True, "ratings": {}, "bad": []}
    if not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
        # Skip unless openjev already in VRAM; never cold-start mid plan/inkling.
        return {"disabled": True, "ratings": {}, "bad": [], "deferred": "decisions_not_ready"}

    # Cap to keep System One state small / cheap
    urls = urls[:8]
    lines = [f"Topic: {name!r} (wiki kind={kind}).", "URLs to evaluate:"]
    for i, u in enumerate(urls):
        lines.append(f"[{i}] {u}")
    if web_snippets:
        lines.append("\nSearch snippets (may be noisy):")
        lines.append(web_snippets[:1800])
    state = "\n".join(lines)

    questions: dict[str, Any] = {
        "web_section_quality": {
            "type": "score",
            "instructions": (
                f"Overall, how good are these URLs as sources for a second-brain wiki page about {name}?"
            ),
            "criteria": SCORE_LEVELS,
        }
    }
    for i, u in enumerate(urls):
        questions[f"u{i}_ok"] = {
            "type": "noul",
            "instructions": (
                f"Is URL [{i}] a legitimate, on-topic documentation/official/reference source for {name!r} "
                f"(not placeholder, not unrelated SEO clone, not a random vault github raw path)?"
            ),
            "criteria": {
                "true": "Real relevant source for this topic",
                "false": "Junk, placeholder, wrong product, or irrelevant",
            },
        }
        questions[f"u{i}_kind"] = {
            "type": "choice",
            "instructions": f"Best label for URL [{i}] relative to {name!r}:",
            "criteria": {
                "official": "Official product/docs/github of the topic",
                "reference": "Credible wiki/docs/man page about the topic",
                "tangential": "Related but not primary",
                "wrong": "Wrong product or misleading SEO",
                "junk": "Placeholder, spam, or fabricated path",
            },
        }

    try:
        resp = decisions_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        log.warning("Decisions link verify failed: %s", exc)
        return {"disabled": False, "error": str(exc), "ratings": {}, "bad": []}

    if resp.get("disabled"):
        return {"disabled": True, "ratings": {}, "bad": []}

    answers = resp.get("answers") or {}
    ratings: dict[str, Any] = {}
    bad: list[dict[str, Any]] = []
    for i, u in enumerate(urls):
        noul = float((answers.get(f"u{i}_ok") or {}).get("noul") or 1.0)
        choice = (answers.get(f"u{i}_kind") or {}).get("choice")
        row = {"url": u, "noul": noul, "label": choice}
        ratings[u] = row
        if noul < 0.4 or choice in {"wrong", "junk"}:
            bad.append(row)

    tq = answers.get("web_section_quality") or {}
    try:
        overall = float(tq.get("score")) if tq.get("score") is not None else None
    except (TypeError, ValueError):
        overall = None

    return {
        "disabled": False,
        "ratings": ratings,
        "bad": bad,
        "overall_score": overall,
        "raw_answers": answers,
    }


def sanitize_urls(text: str, bad_urls: list[str]) -> str:
    """Strip known-bad URLs; leave a short note so rewrite can fix."""
    out = text
    for u in bad_urls:
        out = out.replace(u, "(ссылка отброшена: ненадёжный/placeholder URL)")
    return out


def verify_links(
    *,
    name: str,
    kind: str,
    draft_md: str,
    web_snippets: str = "",
) -> dict[str, Any]:
    """
    Returns:
      problems: list[str]  (empty = ok)
      bad_urls: list[str]
      report: dict
      sanitized_md: optional cleaned draft if only local junk stripped
    """
    if not link_verify_enabled():
        return {"problems": [], "bad_urls": [], "report": {"disabled": True}, "sanitized_md": draft_md}

    urls = extract_urls(draft_md)
    problems: list[str] = []
    bad_urls: list[str] = []
    local_hits: dict[str, list[str]] = {}

    for u in urls:
        hits = local_url_problems(u, name=name)
        if hits:
            local_hits[u] = hits
            bad_urls.append(u)
            problems.append(f"bad_url:{u[:120]}")

    http_results: dict[str, Any] = {}
    if http_check_enabled():
        for u in urls:
            if u in bad_urls:
                continue
            probe = http_probe(u)
            http_results[u] = probe
            if not probe.get("ok") and not probe.get("soft"):
                bad_urls.append(u)
                problems.append(f"http_fail:{u[:120]}:{probe.get('status') or probe.get('error')}")

    decision_report = decisions_rate_urls(name=name, kind=kind, urls=[u for u in urls if u not in bad_urls], web_snippets=web_snippets)
    for row in decision_report.get("bad") or []:
        u = row["url"]
        if u not in bad_urls:
            bad_urls.append(u)
            problems.append(f"jev_bad_url:{u[:120]}:noul={row.get('noul')}:label={row.get('label')}")

    overall = decision_report.get("overall_score")
    if overall is not None and overall < 1.2 and urls:
        problems.append(f"jev_web_score_low:{overall:.2f}")

    sanitized = sanitize_urls(draft_md, bad_urls) if bad_urls else draft_md

    return {
        "problems": problems,
        "bad_urls": bad_urls,
        "report": {
            "urls": urls,
            "local_hits": local_hits,
            "http": http_results,
            "decisions": {
                "disabled": decision_report.get("disabled"),
                "overall_score": overall,
                "bad": decision_report.get("bad"),
                "error": decision_report.get("error"),
            },
        },
        "sanitized_md": sanitized,
    }

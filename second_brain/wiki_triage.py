"""Local triage + optional Decisions batch triage for wiki candidates."""

from __future__ import annotations

import logging
import re
from typing import Any

# Medicine / household / pure lifestyle — not second-brain wiki atoms
MED_LIFE_PATTERNS = [
    r"\b(symptom|symptoms|pain|relief|fever|migraine|menstruat|period|ovulat|pregnan|"
    r"weight\s*fluctuat|heat\s*exhaust|eye\s*pain|sleep\s*hygiene|diet|calorie|"
    r"blood\s*pressure|diabetes|acne|constipation|diarrhea|nausea|vomit|"
    r"таблетк|симптом|боль|гастрит|менструа|похуд|диета|калори)\b",
    r"\b(daily\s+weight|irregularity\s+brief\s+periods|double\s+menstruation)\b",
]

# Chat-export residue titles — usually not durable wiki terms
CHAT_NOISE_PATTERNS = [
    r"^grok[-_ ].{40,}",  # long grok chat titles
    r"^cursor[-_ ].{40,}",
    r"(?i)\b(explained|how\s+to\s+fix|should\s+i|is\s+it\s+normal|помоги|как\s+мне)\b",
]

# Generic / vague atoms that pollute the queue (not durable second-brain cards)
GENERIC_NAME_EXACT = {
    "desktop app",
    "desktop environment",
    "local endpoint",
    "api mode",
    "model download",
    "backup option",
    "web research",
    "browser research",
    "production research",
    "ci/cd pipeline",
    "ci/cd tool",
    "coder model",
    "debug mode",
    "context noise",
    "node.js",
    "nodejs",
    "captcha",
    "kanban",
    "matrix",
    "desktop",
    "ideas",
    "docker",
    "linux",
    "python",
    "excel",
    "github",
    "oracle",
    "redis",
    "react",
    "markdown",
    "sqlite",
    "ce",  # train CE metric, not a wiki atom alone
}

GENERIC_NAME_PATTERNS = [
    r"(?i)^(backup|debug|api|desktop|local|model|coder)\s+(option|mode|app|endpoint|environment|download|tool)$",
    r"(?i)^(web|browser|production)\s+research$",
    r"(?i)^ci/?cd\s+(pipeline|tool)$",
    r"(?i)^(tool|option|mode|endpoint|environment|pipeline|stack|layer|noise)\s*$",
]

TECH_HINTS = [
    r"(?i)\b(api|sdk|cli|mcp|db|sql|docker|kubernetes|k8s|linux|python|node|npm|"
    r"framework|server|protocol|compiler|runtime|postgres|redis|nginx|fastapi|"
    r"obsidian|figma|ffmpeg|graphql|dbt|airflow|superset|power\s*bi)\b",
    r"(?i)\.(js|ts|py|go|rs|java)$",
]

TERM_HINTS = [
    r"^[A-Z0-9][A-Z0-9\-_/]{1,12}$",  # short acronyms ELT, EDR, GraphQL-ish
    r"(?i)^(etl|elt|olap|oltp|rag|rlhf|rl|llm|mcp|bi|crm|erp|ci/?cd)$",
]


def _norm(text: str) -> str:
    """Lowercase and turn _/- into spaces so token regexes work on chat titles."""
    t = (text or "").casefold()
    return re.sub(r"[_\-/]+", " ", t)


def _blob(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("name") or ""),
        str(item.get("why_seen") or ""),
        str(item.get("domain_hint") or ""),
        " ".join(str(a) for a in (item.get("aliases") or [])),
        " ".join(str(p) for p in (item.get("source_paths") or [])[:8]),
    ]
    return "\n".join(parts)


def local_skip_reason(item: dict[str, Any]) -> str | None:
    """Return skip reason if item should not become a wiki page."""
    name = str(item.get("name") or "").strip()
    blob = _blob(item)
    low = _norm(blob)
    name_n = _norm(name)

    for pat in MED_LIFE_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            return "local_skip:medicine_or_lifestyle"

    if name_n in GENERIC_NAME_EXACT:
        return f"local_skip:generic_name:{name[:60]}"
    for pat in GENERIC_NAME_PATTERNS:
        if re.search(pat, name.strip()):
            return f"local_skip:generic_pattern:{name[:60]}"
    # Vague 2-word English fluff without a product/tool anchor
    if (
        not re.search(r"[а-яё]", name, re.IGNORECASE)
        and len(name.split()) == 2
        and name == name.lower()
        and re.search(
            r"(?i)\b(mode|option|tool|app|endpoint|environment|download|research|pipeline|noise|layer|stack)\b",
            name,
        )
        and not re.search(
            r"(?i)\b(mcp|sdk|cli|kubernetes|obsidian|cursor|fastapi|postgres|graphql|docker)\b",
            blob,
        )
    ):
        return f"local_skip:vague_en_phrase:{name[:60]}"

    # Life/Raw medical chat paths
    for p in item.get("source_paths") or []:
        pl = _norm(str(p))
        if " life " in f" {pl} " and re.search(r"(health|medic|symptom|weight|pain)", pl):
            return "local_skip:life_health_source"

    for pat in CHAT_NOISE_PATTERNS:
        if re.search(pat, name, re.IGNORECASE) or re.search(pat, name_n, re.IGNORECASE):
            if any(re.search(t, blob) for t in TECH_HINTS):
                if len(name) < 48 and not re.search(
                    r"(pain|symptom|weight|menstru|heat\s*exhaust|diet|relief)", name_n
                ):
                    continue
            if re.search(r"(pain|symptom|weight|menstru|heat\s*exhaust|eye\s*pain|diet|relief)", name_n):
                return f"local_skip:chat_noise_health:{name[:60]}"
            if len(name) > 55 and name_n.startswith(("grok ", "cursor ")):
                return f"local_skip:long_chat_title:{name[:60]}"

    return None


def infer_kind(item: dict[str, Any]) -> str:
    """Best-effort kind; prefer demoting false technologies."""
    name = str(item.get("name") or "").strip()
    kind = str(item.get("kind") or "term").strip().lower()
    if kind not in {"technology", "term", "concept"}:
        kind = "term"
    blob = _blob(item)
    tech = any(re.search(p, blob) for p in TECH_HINTS)
    termish = bool(re.match(r"^[A-Za-z][A-Za-z0-9+.#-]{1,24}$", name)) and " " not in name.strip()

    # Long phrase / comparison → concept
    if len(name) > 40 or re.search(r"(?i)\b(vs\.?|versus|pattern|class|genre|approach)\b", name):
        if not tech:
            return "concept"
        # "Scatter Plot vs Boxplot..." is concept even with tech words
        if re.search(r"(?i)\bvs\.?\b", name) or name.count(" ") >= 4:
            return "concept"

    # Rankings / lists / non-installable brands of lists
    if re.search(r"(?i)\b(fortune\s*500|global\s*500)\b", name):
        return "term"

    if kind == "technology" and not tech:
        if termish:
            return "term"
        return "concept"

    if kind == "technology" and tech and termish and not re.search(
        r"(?i)\b(install|sdk|cli|server|framework|engine|studio|runtime)\b", blob
    ):
        # GraphQL-like: can be technology OR term; keep technology if explicit product words else term ok
        if re.search(r"(?i)^(graphql|grpc|http|tcp|udp|oauth|jwt|sso)$", name):
            return "term"

    if kind == "term" and tech and re.search(
        r"(?i)\b(framework|ide|database|server|engine|cli|sdk)\b", blob
    ):
        return "technology"

    return kind


def apply_kind(item: dict[str, Any], new_kind: str) -> bool:
    """Mutate item kind if changed. Returns True if changed."""
    if new_kind not in {"technology", "term", "concept"}:
        return False
    old = item.get("kind")
    if old == new_kind:
        return False
    item["kind"] = new_kind
    item["kind_fixed_from"] = old
    return True


def kind_after_schema_fail(item: dict[str, Any], problems: list[str]) -> str | None:
    """If technology draft fails missing install headings, demote."""
    kind = str(item.get("kind") or "")
    if kind != "technology":
        return None
    join = " ".join(problems)
    if "Как скачать" in join or "Как использовать" in join:
        # demote based on name shape
        name = str(item.get("name") or "")
        if re.match(r"^[A-Za-z][A-Za-z0-9+.#-]{1,24}$", name) and " " not in name:
            return "term"
        return "concept"
    return None


def decisions_triage_candidates(
    items: list[dict[str, Any]],
    *,
    max_items: int = 24,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Batch Decisions triage: is_worthy + kind. Mutates items; returns skip reports."""
    from . import decisions_client

    if not items:
        return []
    if not decisions_client.decisions_enabled():
        return []
    if not force and not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
        return []

    batch = items[: max(1, int(max_items))]
    lines = ["Wiki candidate triage for second-brain atoms.", "Candidates:"]
    for i, item in enumerate(batch):
        name = str(item.get("name") or "")
        kind = str(item.get("kind") or "term")
        why = str(item.get("why_seen") or "")[:180]
        lines.append(f"[{i}] name={name!r} kind={kind} why={why}")
    state = "\n".join(lines)
    questions: dict[str, Any] = {}
    for i, item in enumerate(batch):
        name = str(item.get("name") or "")
        questions[f"w{i}"] = {
            "type": "noul",
            "instructions": (
                f"Is candidate [{i}] ({name!r}) worthy of a durable encyclopedic wiki card "
                "(not medicine/lifestyle, not chat residue, not a vague generic phrase)?"
            ),
            "criteria": {
                "true": "Durable wiki atom for IT/creative/work knowledge",
                "false": "Junk, lifestyle, chat noise, or too generic",
            },
        }
        questions[f"k{i}"] = {
            "type": "choice",
            "instructions": f"Best wiki kind for candidate [{i}] ({name!r}):",
            "criteria": {
                "technology": "Installable product, language, framework, CLI, DB, protocol",
                "term": "Acronym or short named notion",
                "concept": "Genre, class, abstraction, pattern",
            },
        }
    try:
        resp = decisions_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        logging.warning("decisions_triage_candidates failed: %s", exc)
        return []
    if resp.get("disabled"):
        return []
    answers = resp.get("answers") or {}
    skipped: list[dict[str, Any]] = []
    for i, item in enumerate(batch):
        worth = float((answers.get(f"w{i}") or {}).get("noul") or 1.0)
        kind = (answers.get(f"k{i}") or {}).get("choice")
        item["jev_worthy"] = worth
        if kind in {"technology", "term", "concept"}:
            apply_kind(item, kind)
            item["jev_kind"] = kind
        if worth < 0.4:
            reason = f"decision_skip:not_worthy={worth:.2f}"
            item["decision_skip"] = reason
            skipped.append({"name": item.get("name"), "reason": reason})
    return skipped

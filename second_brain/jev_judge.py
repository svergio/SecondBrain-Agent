"""Our Jev-based quality gate for second_brain drafts (not a third-party product)."""

from __future__ import annotations

import logging
from typing import Any

from . import jev_client
from .wiki_schema import required_headings

log = logging.getLogger(__name__)

# Score criteria levels 0..3
TEMPLATE_LEVELS = [
    "Broken or meta dump, missing core sections",
    "Partially structured but major sections weak or wrong kind",
    "Usable wiki page with minor gaps",
    "Strong wiki page matching required template",
]


def judge_wiki_draft(
    *,
    kind: str,
    name: str,
    draft_md: str,
    web_snippets: str = "",
) -> dict[str, Any]:
    """
    Returns:
      decision: pass | rewrite | reject
      reasons: list[str]
      answers: dict
      disabled: bool
    """
    headings = ", ".join(required_headings(kind))
    state = (
        f"Wiki draft for name={name!r} kind={kind!r}.\n"
        f"Required headings: {headings}\n\n"
        f"DRAFT:\n{draft_md[:6000]}\n\n"
        f"WEB_SNIPPETS:\n{(web_snippets or 'none')[:2500]}"
    )

    if not jev_client.jev_enabled():
        return {
            "decision": "pass",
            "reasons": ["jev_disabled"],
            "answers": {},
            "disabled": True,
        }

    questions = {
        "template_quality": {
            "type": "score",
            "instructions": (
                f"How well does DRAFT match a second-brain wiki page for kind={kind} "
                f"named {name}, with the required headings "
                f"(note language from locale pack)?"
            ),
            "criteria": TEMPLATE_LEVELS,
        },
        "not_junk": {
            "type": "noul",
            "instructions": (
                "Is this a real technical/conceptual wiki note (not medicine-only, not pure lifestyle, "
                "not a raw field dump of kind/name/aliases)?"
            ),
            "criteria": {
                "true": "Legitimate wiki reference atom for IT/creative/work knowledge",
                "false": "Junk, medicine-only, household, or meta field dump",
            },
        },
        "install_grounded": {
            "type": "noul",
            "instructions": (
                "If the draft claims specific download/install URLs or commands, are they supported by "
                "WEB_SNIPPETS or clearly marked as needing verification? If there are no install claims, answer yes."
            ),
            "criteria": {
                "true": "No inventing; claims grounded or explicitly uncertain",
                "false": "Invented official URLs/commands not supported by snippets",
            },
        },
        "kind_choice": {
            "type": "choice",
            "instructions": f"Best kind for this page currently labeled {kind}:",
            "criteria": {
                "technology": "Installable product, language, framework, CLI, DB, protocol",
                "term": "Acronym or short named notion",
                "concept": "Genre, class, abstraction, pattern",
            },
        },
    }

    try:
        resp = jev_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        log.warning("Jev judge call failed, falling back to pass+local schema: %s", exc)
        return {
            "decision": "pass",
            "reasons": [f"jev_error:{exc}"],
            "answers": {},
            "disabled": False,
            "error": str(exc),
        }

    if resp.get("disabled"):
        return {
            "decision": "pass",
            "reasons": ["jev_disabled_or_no_key"],
            "answers": {},
            "disabled": True,
        }

    answers = resp.get("answers") or {}
    reasons: list[str] = []
    decision = "pass"

    tq = answers.get("template_quality") or {}
    score_val = tq.get("score")
    try:
        score_f = float(score_val) if score_val is not None else 2.0
    except (TypeError, ValueError):
        score_f = 2.0

    not_junk = float((answers.get("not_junk") or {}).get("noul") or 1.0)
    install_ok = float((answers.get("install_grounded") or {}).get("noul") or 1.0)
    kind_choice = (answers.get("kind_choice") or {}).get("choice")

    if not_junk < 0.35:
        decision = "reject"
        reasons.append(f"not_junk={not_junk:.2f}")
    elif score_f < 1.2:
        decision = "rewrite"
        reasons.append(f"template_score={score_f:.2f}")
    elif score_f < 2.0 or install_ok < 0.4:
        decision = "rewrite"
        reasons.append(f"template_score={score_f:.2f},install={install_ok:.2f}")

    if kind_choice and kind_choice != kind and decision == "pass":
        reasons.append(f"kind_suggest={kind_choice}")

    return {
        "decision": decision,
        "reasons": reasons or ["ok"],
        "answers": answers,
        "disabled": False,
        "suggested_kind": kind_choice,
        "score": score_f,
        "not_junk": not_junk,
        "install_ok": install_ok,
    }


def judge_intake_route(*, family: str, summary: str, title: str) -> dict[str, Any]:
    if not jev_client.jev_enabled():
        return {"decision": "pass", "disabled": True, "suggested_family": family}

    state = f"title={title}\nfamily_proposed={family}\nsummary={summary[:2000]}"
    questions = {
        "should_write": {
            "type": "noul",
            "instructions": "Is this durable enough to promote as a family note (not noisy chat residue)?",
        },
        "family": {
            "type": "choice",
            "instructions": "Best second-brain family for this note:",
            "criteria": {
                "Ideas": "reusable ideas/frameworks",
                "Creative": "creative worlds/scenes",
                "Startups": "product/market",
                "AI": "AI practice/agents/models",
                "Work-Dev": "employer/client engineering",
                "Pet-Projects": "personal builds",
                "Homelab": "self-host/hardware",
                "Roleplay": "live play materials",
                "Life": "personal ops (non-sensitive)",
                "Entertainment": "media/games taste",
            },
        },
    }
    try:
        resp = jev_client.ask_many(state, questions)
    except Exception as exc:  # noqa: BLE001
        return {"decision": "pass", "disabled": False, "error": str(exc), "suggested_family": family}
    if resp.get("disabled"):
        return {"decision": "pass", "disabled": True, "suggested_family": family}
    answers = resp.get("answers") or {}
    should = float((answers.get("should_write") or {}).get("noul") or 1.0)
    fam = (answers.get("family") or {}).get("choice") or family
    if should < 0.4:
        return {"decision": "review", "disabled": False, "suggested_family": fam, "should_write": should}
    return {"decision": "pass", "disabled": False, "suggested_family": fam, "should_write": should}

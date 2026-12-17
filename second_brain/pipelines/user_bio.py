"""Build living BIO + priorities timeline under Promotion/."""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..obsidian_format import FRONTMATTER_RE, ensure_frontmatter, today_iso
from ..temporal import parse_fm_field

PROFILE_REL = "Promotion/_User_Profile.md"
TIMELINE_REL = "Promotion/_Priorities_Timeline.md"

_BIO_FAMILIES = (
    "Startups",
    "Pet-Projects",
    "Work-Dev",
    "AI",
    "Homelab",
    "Life",
    "Creative",
)
_PRIORITY_ORDER = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _fm_title(text: str, fallback: str) -> str:
    m = FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if m:
        mm = re.search(r'(?m)^title:\s*[\"\']?(.+?)[\"\']?\s*$', m.group(1))
        if mm:
            return mm.group(1).strip().strip('"')
    hm = re.search(r"(?m)^#\s+(.+)$", text)
    return (hm.group(1).strip() if hm else fallback)


def _iter_family_notes(vault: Path) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    for fam in _BIO_FAMILIES:
        root = vault / fam
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            if path.name.startswith("_"):
                continue
            rel = str(path.relative_to(vault)).replace("\\", "/")
            text = _read(path)
            if not text.strip():
                continue
            pri = (parse_fm_field(text, "priority") or "").lower()
            if pri not in _PRIORITY_ORDER:
                # infer from tags
                if "priority/p0" in text:
                    pri = "p0"
                elif "priority/p1" in text:
                    pri = "p1"
                elif "priority/p2" in text:
                    pri = "p2"
                elif "priority/p3" in text:
                    pri = "p3"
                else:
                    pri = "p2"
            notes.append(
                {
                    "rel": rel,
                    "family": fam,
                    "title": _fm_title(text, path.stem),
                    "priority": pri,
                    "source_date": parse_fm_field(text, "source_date"),
                    "as_of": parse_fm_field(text, "as_of"),
                    "updated": parse_fm_field(text, "updated"),
                    "provenance": parse_fm_field(text, "provenance"),
                    "status": parse_fm_field(text, "status") or "active",
                    "has_evolution": "## Эволюция решений" in text,
                }
            )
    promo = vault / "Promotion"
    if promo.is_dir():
        for path in sorted(promo.glob("*.md")):
            if path.name.startswith("_"):
                continue
            rel = str(path.relative_to(vault)).replace("\\", "/")
            text = _read(path)
            notes.append(
                {
                    "rel": rel,
                    "family": "Promotion",
                    "title": _fm_title(text, path.stem),
                    "priority": (parse_fm_field(text, "priority") or "p1").lower(),
                    "source_date": parse_fm_field(text, "source_date"),
                    "as_of": parse_fm_field(text, "as_of"),
                    "updated": parse_fm_field(text, "updated"),
                    "provenance": parse_fm_field(text, "provenance"),
                    "status": parse_fm_field(text, "status") or "active",
                    "has_evolution": "## Эволюция решений" in text,
                }
            )
    return notes


def _month_key(iso: str) -> str:
    if not iso or len(iso) < 7:
        return "unknown"
    return iso[:7]


def build_user_profile_markdown(notes: list[dict[str, Any]], *, as_of: str) -> str:
    active = [n for n in notes if n.get("priority") in {"p0", "p1"} and n.get("status") != "archived"]
    active.sort(key=lambda n: (_PRIORITY_ORDER.get(str(n.get("priority")), 9), str(n.get("title"))))
    by_fam: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in notes:
        by_fam[str(n.get("family"))].append(n)

    lines = [
        "# User Profile — живое BIO",
        "",
        f"> [!abstract] Актуальный срез на `{as_of}`",
        "> Карта стека, активных личных проектов и принципов. Обновляется пайплайном `user-bio`.",
        "",
        "## Стек, железо и инфраструктура",
        "",
        "- Локальные LLM через OpenAI-совместимый провайдер (llama-swap / OMLX / иной).",
        "- Obsidian vault + second-brain pipelines.",
        "",
        "## Активные проекты (p0 / p1)",
        "",
    ]
    if not active:
        lines.append("_Пока нет заметок с priority p0/p1 — проставь приоритеты в семействах._")
        lines.append("")
    else:
        for n in active:
            link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
            lines.append(
                f"- **{n['priority']}** [[{link}|{n['title']}]] "
                f"(`{n['family']}`"
                + (f", as_of {n['as_of']}" if n.get("as_of") else "")
                + ")"
            )
        lines.append("")

    lines.extend(["## Карта по семействам", ""])
    for fam in _BIO_FAMILIES:
        items = by_fam.get(fam) or []
        if not items:
            continue
        lines.append(f"### {fam}")
        lines.append("")
        for n in sorted(items, key=lambda x: (_PRIORITY_ORDER.get(str(x.get("priority")), 9), x["title"]))[:12]:
            link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
            lines.append(f"- `{n['priority']}` [[{link}|{n['title']}]]")
        lines.append("")

    originated = [n for n in notes if n.get("provenance") == "originated"][:8]
    endorsed = [n for n in notes if n.get("provenance") == "endorsed"][:8]
    lines.extend(["## Принципы и предпочтения", ""])
    if originated or endorsed:
        for n in originated:
            link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
            lines.append(f"- originated: [[{link}|{n['title']}]]")
        for n in endorsed:
            link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
            lines.append(f"- endorsed: [[{link}|{n['title']}]]")
    else:
        lines.append(
            "- Предпочитай in-place эволюцию решений вместо плоской перезаписи; "
            "Wiki — поверх семей и Promotion."
        )
    lines.append("")
    return "\n".join(lines)


def build_priorities_timeline_markdown(notes: list[dict[str, Any]], *, as_of: str) -> str:
    by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in notes:
        key = _month_key(str(n.get("source_date") or n.get("as_of") or n.get("updated") or ""))
        by_month[key].append(n)

    lines = [
        "# Priorities Timeline",
        "",
        f"> [!info] Историчность фокуса · обновлено `{as_of}`",
        "> Сдвиги p0/p1 и заметки с секцией «Эволюция решений».",
        "",
    ]
    months = sorted((m for m in by_month if m != "unknown"), reverse=True)
    if "unknown" in by_month:
        months.append("unknown")
    for month in months:
        items = by_month[month]
        focus = [n for n in items if n.get("priority") in {"p0", "p1"}]
        evo = [n for n in items if n.get("has_evolution")]
        lines.append(f"## {month}")
        lines.append("")
        if focus:
            lines.append("Фокус (p0/p1):")
            for n in sorted(focus, key=lambda x: _PRIORITY_ORDER.get(str(x.get("priority")), 9))[:10]:
                link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
                lines.append(f"- `{n['priority']}` [[{link}|{n['title']}]] ({n['family']})")
        else:
            lines.append("_Нет явных p0/p1 в этом месяце._")
        lines.append("")
        if evo:
            lines.append("Эволюция решений:")
            for n in evo[:8]:
                link = n["rel"][:-3] if str(n["rel"]).endswith(".md") else n["rel"]
                lines.append(f"- [[{link}|{n['title']}]]")
            lines.append("")
    return "\n".join(lines)


def profile_excerpt(vault: Path, *, max_chars: int = 6000) -> str:
    path = vault / PROFILE_REL
    if not path.is_file():
        return ""
    text = _read(path)
    if len(text) > max_chars:
        return text[: max_chars - 20].rstrip() + "\n…[truncated]\n"
    return text


def timeline_excerpt(vault: Path, *, max_chars: int = 4000) -> str:
    path = vault / TIMELINE_REL
    if not path.is_file():
        return ""
    text = _read(path)
    if len(text) > max_chars:
        return text[: max_chars - 20].rstrip() + "\n…[truncated]\n"
    return text


def run_user_bio(vault: Path, *, dry_run: bool = False) -> dict[str, Any]:
    as_of = today_iso()
    notes = _iter_family_notes(vault)
    profile_body = build_user_profile_markdown(notes, as_of=as_of)
    timeline_body = build_priorities_timeline_markdown(notes, as_of=as_of)
    profile_md = ensure_frontmatter(
        profile_body,
        title="User Profile",
        family="Promotion",
        note_type="profile",
        status="active",
        tags=["promotion", "profile", "priority/p0"],
        source_date=as_of,
        as_of=as_of,
        priority="p0",
        provenance="ai-inferred",
    )
    timeline_md = ensure_frontmatter(
        timeline_body,
        title="Priorities Timeline",
        family="Promotion",
        note_type="timeline",
        status="active",
        tags=["promotion", "timeline", "priority/p1"],
        source_date=as_of,
        as_of=as_of,
        priority="p1",
        provenance="ai-inferred",
    )
    out: dict[str, Any] = {
        "ok": True,
        "as_of": as_of,
        "notes_scanned": len(notes),
        "profile": PROFILE_REL,
        "timeline": TIMELINE_REL,
        "dry_run": dry_run,
        "active_p0_p1": sum(1 for n in notes if n.get("priority") in {"p0", "p1"}),
    }
    if dry_run:
        out["profile_chars"] = len(profile_md)
        out["timeline_chars"] = len(timeline_md)
        return out

    promo = vault / "Promotion"
    promo.mkdir(parents=True, exist_ok=True)
    profile_out = profile_md if profile_md.endswith("\n") else profile_md + "\n"
    timeline_out = timeline_md if timeline_md.endswith("\n") else timeline_md + "\n"
    (vault / PROFILE_REL).write_text(profile_out, encoding="utf-8")
    (vault / TIMELINE_REL).write_text(timeline_out, encoding="utf-8")
    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault)
    try:
        from ..tools import tool_obsidian_put

        tool_obsidian_put(PROFILE_REL, profile_out)
        tool_obsidian_put(TIMELINE_REL, timeline_out)
    except Exception as exc:  # noqa: BLE001
        logging.info("user-bio disk write ok; obsidian sync skipped: %s", exc)
    finally:
        if prev is not None:
            os.environ["SECOND_BRAIN_VAULT"] = prev
        else:
            os.environ.pop("SECOND_BRAIN_VAULT", None)
    logging.info("user-bio wrote %s and %s (%d notes)", PROFILE_REL, TIMELINE_REL, len(notes))
    return out


def run_user_bio_sync(vault: Path, **kwargs: Any) -> dict[str, Any]:
    return run_user_bio(vault, **kwargs)

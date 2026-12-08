from __future__ import annotations

import datetime as dt
import re
from typing import Any

from . import config

_FAMILIES = (
    "Ideas",
    "Creative",
    "Startups",
    "AI",
    "Work-Dev",
    "Pet-Projects",
    "Homelab",
    "Roleplay",
    "Life",
    "Entertainment",
)

_FAMILY_ALIASES = {
    "homelab": "Homelab",
    "хоумлаб": "Homelab",
    "home lab": "Homelab",
    "work-dev": "Work-Dev",
    "workdev": "Work-Dev",
    "работа": "Work-Dev",
    "pet": "Pet-Projects",
    "pet-projects": "Pet-Projects",
    "ideas": "Ideas",
    "идеи": "Ideas",
    "wiki": "Wiki",
    "ai": "AI",
    "life": "Life",
    "жизнь": "Life",
    "startups": "Startups",
    "creative": "Creative",
    "roleplay": "Roleplay",
    "entertainment": "Entertainment",
}


def guess_families(task: str, *, limit: int = 2) -> list[str]:
    text = (task or "").casefold()
    found: list[str] = []
    for fam in _FAMILIES:
        if fam.casefold() in text and fam not in found:
            found.append(fam)
        if len(found) >= limit:
            return found
    for alias, fam in _FAMILY_ALIASES.items():
        if alias in text and fam not in found and fam != "Wiki":
            found.append(fam)
        if len(found) >= limit:
            break
    return found[:limit]


def _calendar_line() -> str:
    now = dt.datetime.now().astimezone()
    utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    return f"local={now.isoformat(timespec='seconds')} utc={utc.isoformat()} weekday={now.strftime('%A')}"


def _rag_hits(task: str, k: int = 2) -> list[str]:
    q = re.sub(r"\s+", " ", (task or "").strip())[:240]
    if not q:
        return []
    try:
        from . import vault_rag

        st = vault_rag.status()
        if not st.get("exists") or int(st.get("chunks") or 0) < 1:
            return ["(vault_rag empty — skip snapshot)"]
        hits = vault_rag.search(config.vault_root(), q, k=max(1, min(k, 4)))
    except Exception as exc:  # noqa: BLE001
        return [f"(vault_rag unavailable: {type(exc).__name__})"]
    rows: list[str] = []
    for hit in hits[:k]:
        if isinstance(hit, dict):
            path = str(hit.get("path") or hit.get("rel") or hit.get("id") or "")
            snippet = str(hit.get("snippet") or hit.get("text") or hit.get("preview") or "")[:180]
            score = hit.get("score")
            score_s = f" score={score}" if score is not None else ""
            rows.append(f"- {path}{score_s}: {snippet}")
        else:
            rows.append(f"- {str(hit)[:220]}")
    return rows


def _home_pointers(families: list[str]) -> list[str]:
    vault = config.vault_root()
    rows: list[str] = []
    for fam in families:
        home = vault / fam / "_HOME.md"
        if home.is_file():
            rows.append(f"- {fam}/_HOME.md (exists)")
        else:
            rows.append(f"- {fam}/_HOME.md (missing — create via hubs if needed)")
    wiki_home = vault / "Wiki" / "_HOME.md"
    if wiki_home.is_file():
        rows.append("- Wiki/_HOME.md (exists)")
    root_home = vault / "_SECOND_BRAIN_HOME.md"
    if root_home.is_file():
        rows.append("- _SECOND_BRAIN_HOME.md (exists)")
    return rows


def build_vault_grounding(task: str, *, rag_k: int = 2) -> str:
    """Short navigational snapshot injected at agent start (not full vault dump)."""
    vault = config.vault_root()
    families = guess_families(task)
    lines = [
        "## Vault grounding",
        f"- vault: `{vault}`",
        f"- now: {_calendar_line()}",
    ]
    if families:
        lines.append(f"- guessed families: {', '.join(families)}")
        homes = _home_pointers(families)
        if homes:
            lines.append("- hubs:")
            lines.extend(homes)
    else:
        homes = _home_pointers([])
        if homes:
            lines.append("- hubs:")
            lines.extend(homes)
    hits = _rag_hits(task, k=rag_k)
    if hits:
        lines.append("- vault_rag snapshot:")
        lines.extend(hits)
    lines.append(
        "- Prefer vault_rag → obsidian_get/_HOME/hubs → vault_grep; never write Важно/."
    )
    return "\n".join(lines)


def prepend_grounding(task: str, *, enabled: bool = True) -> str:
    if not enabled:
        return task
    block = build_vault_grounding(task)
    return f"{block}\n\n## Task\n{task}"

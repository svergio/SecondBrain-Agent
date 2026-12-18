"""Light web research for hybrid planner execute step."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..link_verify import decisions_filter_searx_snippets
from ..tools import tool_fetch_url, tool_web_search


def run_web_research(
    vault: Path,
    *,
    url: str = "",
    query: str = "",
    max_chars: int = 8000,
) -> dict[str, Any]:
    del vault  # reserved for future vault-relative log
    q = (query or "").strip()
    u = (url or "").strip()
    parts: list[str] = []
    if q:
        try:
            searx = tool_web_search(q, max_results=8)
            # Force filter when this is a dedicated research step (safe to warm Decisions).
            # force=False: skip Decisions mid foreign-model phase (broker exclusive batches only)
            searx = decisions_filter_searx_snippets(q, searx, force=False)
            parts.append(f"## searx\n{searx}")
        except Exception as exc:  # noqa: BLE001
            parts.append(f"## searx error\n{exc}")
    if u:
        try:
            parts.append(f"## fetch {u}\n{tool_fetch_url(u, max_chars=max_chars)}")
        except Exception as exc:  # noqa: BLE001
            parts.append(f"## fetch error\n{exc}")
    if not parts:
        return {"ok": False, "error": "web-research requires --url and/or query field q"}
    text = "\n\n".join(parts)
    return {"ok": True, "chars": len(text), "text": text[: max_chars * 2]}
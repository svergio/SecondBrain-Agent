"""Vault query agent: answer with note paths; optional file-back."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..gpu_lock import acquire_gpu
from ..harness import run_agent_loop
from ..safety import assert_obsidian_writable
from ..tools import tool_obsidian_append, tool_obsidian_put

FILEBACK_ROOTS = (
    "Ideas/",
    "Creative/",
    "Startups/",
    "AI/",
    "Work-Dev/",
    "Pet-Projects/",
    "Homelab/",
    "Roleplay/",
    "Life/",
    "Entertainment/",
    "Wiki/",
    "Promotion/",
)

PATH_RE = re.compile(r"`([A-Za-zА-Яа-я0-9_./\- ]+\.md)`|(?<!\[)\[\[([^\]]+?)\]\]")


def _assert_fileback(rel: str) -> str:
    norm = rel.replace("\\", "/").lstrip("/")
    assert_obsidian_writable(norm)
    if not any(norm.startswith(p) for p in FILEBACK_ROOTS):
        raise PermissionError(f"file-back not allowed for {norm}")
    if "/_machine/" in f"/{norm}/" or norm.endswith("/_machine"):
        raise PermissionError(f"file-back into _machine forbidden: {norm}")
    return norm


def run_query(
    vault: Path,
    question: str,
    *,
    model: str = "",
    max_steps: int = 16,
    max_tokens: int = 1600,
    web: bool = False,
    file_back: str = "",
    append: bool = True,
    session_id: str = "",
    on_step: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    question = (question or "").strip()
    if not question:
        raise ValueError("query requires --q")

    lock = acquire_gpu(vault, "query")
    try:
        chosen = (model or config.handbook_model()).strip()
        system = config.load_prompt("query.md")
        web_line = (
            "Web search ALLOWED via web_search, fetch_url, and scrape_site if vault needs external context."
            if web
            else "Do NOT use web_search / fetch_url / scrape_site; vault only."
        )
        task = f"""User question:
<data source="user">
{question}
</data>

{web_line}

Return the answer with explicit vault note paths in backticks."""
        include = set(
            config.pipeline_tools(
                "query",
                frozenset(
                    {
                        "vault_rag",
                        "vault_grep",
                        "obsidian_search",
                        "obsidian_get",
                        "obsidian_list",
                        "sequentialthinking",
                        "load_skill",
                    }
                ),
            )
        )
        if web:
            include.update({"web_search", "fetch_url", "scrape_site"})
        else:
            include.difference_update({"web_search", "fetch_url", "scrape_site"})
        step_budget = max(int(max_steps or 16), config.pipeline_max_steps("query", default=16))
        sid = (session_id or "").strip()
        result = run_agent_loop(
            task,
            model=chosen,
            max_steps=step_budget,
            max_tokens=max_tokens,
            system_prompt=system,
            agent_name="handbook",
            include_tools=include,
            session_id=sid,
            enable_history=True if sid else None,
            on_step=on_step,
        )
        answer = str(result.get("answer") or result.get("error") or "")
        paths: list[str] = []
        for m in PATH_RE.finditer(answer):
            p = (m.group(1) or m.group(2) or "").strip()
            if p and p not in paths:
                paths.append(p)
        out: dict[str, Any] = {
            "ok": bool(result.get("ok", True)) and not result.get("error"),
            "answer": answer,
            "paths": paths,
            "thoughtHistoryLength": result.get("thoughtHistoryLength"),
            "error": result.get("error"),
        }
        if file_back:
            dest = _assert_fileback(file_back)
            block = (
                f"\n\n## Query file-back\n\n{answer.strip()}\n\n"
                f"Paths: {', '.join(f'`{p}`' for p in paths) or '(none)'}\n"
            )
            if append:
                tool_obsidian_append(dest, block)
            else:
                tool_obsidian_put(dest, f"# Query capture\n{block}")
            out["file_back"] = dest
            logging.info("query file-back -> %s", dest)
        return out
    finally:
        lock.release()

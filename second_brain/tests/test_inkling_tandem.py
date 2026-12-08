"""Tandem architecture: Qwen MoE brain + Inkling tool-loop hands contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def test_delegate_inkling_tools_are_pure_web() -> None:
    from second_brain.model_broker import DELEGATE_INKLING_TOOLS, VAULT_HANDS_INKLING_TOOLS

    assert DELEGATE_INKLING_TOOLS == frozenset(
        {"sequentialthinking", "web_search", "fetch_url", "scrape_site", "calendar_now"}
    )
    assert "vault_rag" not in DELEGATE_INKLING_TOOLS
    assert "obsidian_put" in VAULT_HANDS_INKLING_TOOLS
    assert "vault_rag" in VAULT_HANDS_INKLING_TOOLS
    assert "web_search" not in VAULT_HANDS_INKLING_TOOLS


def test_inkling_deep_search_prompt_exists_and_loads() -> None:
    from second_brain import config

    path = config.PROMPTS_DIR / "inkling_deep_search.md"
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert "Research Dossier" in raw or "dossier" in raw.lower()
    # No hard numeric caps in DeepSearch persona.
    assert "1-2 quer" not in raw.lower()
    assert "top 2-3" not in raw.lower()
    loaded = config.load_prompt("inkling_deep_search.md")
    assert "{decision_model}" not in loaded
    assert config.decision_model() in loaded


def test_wiki_gather_context_uses_unconstrained_inkling(tmp_path: Path) -> None:
    from second_brain.pipelines import wiki as w

    captured: dict[str, Any] = {}

    class FakeBroker:
        pass

    def fake_delegate(broker, task, **kwargs):
        captured["task"] = task
        captured["kwargs"] = kwargs
        return (
            "inkling_ok=True\n## Domain\nredis\n## Verified Findings\n"
            "[E1] https://redis.io — streams\n" + ("x" * 40)
        )

    orig = w.run_inkling_delegate
    orig_allow = w._wiki_allow_delegate
    orig_soft = w._soft_web_seed
    w.run_inkling_delegate = fake_delegate  # type: ignore[assignment]
    w._wiki_allow_delegate = lambda: True  # type: ignore[assignment]
    w._soft_web_seed = lambda _name: ""  # type: ignore[assignment]
    try:
        web, _vault = w.gather_context(
            {"name": "Redis", "kind": "technology", "aliases": ["redis"], "why_seen": "queues"},
            broker=FakeBroker(),  # type: ignore[arg-type]
            parent_model="qwen4-35b-iq2",
        )
    finally:
        w.run_inkling_delegate = orig  # type: ignore[assignment]
        w._wiki_allow_delegate = orig_allow  # type: ignore[assignment]
        w._soft_web_seed = orig_soft  # type: ignore[assignment]

    assert "Research Objective" in captured["task"] or "entity=Redis" in captured["task"]
    assert "1) web_search with 2-4" not in captured["task"]
    assert int(captured["kwargs"].get("max_steps") or 0) >= 24
    assert "redis" in web.lower() or "INKLING" in web


def test_tool_budget_landing_msg_is_english() -> None:
    from second_brain.harness import TOOL_BUDGET_LANDING_MSG

    assert "Tool call budget" in TOOL_BUDGET_LANDING_MSG
    assert "инструмент" not in TOOL_BUDGET_LANDING_MSG.lower()

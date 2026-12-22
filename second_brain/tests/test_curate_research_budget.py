from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from second_brain.pipelines import curation as cur


def _summaries(n: int) -> list[dict[str, Any]]:
    return [{"rel": f"Raw/c{i:02d}.md", "title": f"chat {i}", "chars": 900} for i in range(n)]


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    (tmp_path / "Raw").mkdir()
    return tmp_path


def _stub_research(monkeypatch: pytest.MonkeyPatch, loop_result: dict[str, Any], final: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cur, "existing_families_overview", lambda vault, max_titles=3: [])
    monkeypatch.setattr(cur, "run_agent_loop", lambda task, **kw: loop_result)

    def fake_oneshot(**kwargs: Any) -> str:
        calls.append(kwargs)
        return final

    monkeypatch.setattr(cur, "_oneshot_text", fake_oneshot)
    return calls


TOOL_TRACE = [
    {
        "step": 1,
        "tool": "vault_rag",
        "args": '{"query": "imac target display"}',
        "result": "Homelab/iMac.md score=0.8 ...",
        "reasoning": "KEEP Raw/c01.md | iMac target display | Homelab | Homelab/iMac.md",
        "text": "",
    }
]


def test_empty_final_answer_gets_forced_answer_without_tools(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_research(
        monkeypatch,
        {"ok": True, "answer": "", "trace": TOOL_TRACE},
        "NOISE Raw/c02.md | greeting only\nKEEP Raw/c01.md | iMac | Homelab | -",
    )
    digest = cur.research_curation_batch(vault, _summaries(3), executor_model="inkling-2-mini")
    assert "NOISE Raw/c02.md" in digest
    assert len(calls) == 1
    assert "imac target display" in calls[0]["user"].lower()


def test_empty_answer_and_empty_forced_answer_salvage_trace_lines(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_research(monkeypatch, {"ok": False, "error": "Request timed out.", "trace": TOOL_TRACE}, "")
    digest = cur.research_curation_batch(vault, _summaries(3), executor_model="inkling-2-mini")
    assert digest.strip() == "KEEP Raw/c01.md | iMac target display | Homelab | Homelab/iMac.md"


def test_shards_run_serially_and_stay_small(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []
    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def fake_batch(vault: Path, shard: list[dict[str, Any]], **kw: Any) -> str:
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        sizes.append(len(shard))
        with lock:
            active["now"] -= 1
        return f"KEEP {shard[0]['rel']} | t | Homelab | -"

    monkeypatch.setattr(cur, "research_curation_batch", fake_batch)
    monkeypatch.setattr(cur.config, "pipeline_int", lambda pipe, key, default=0: {
        "parallel_shards": 1,
        "max_candidates_per_shard": 10,
    }.get(key, default))
    digest = cur.research_curation_parallel(vault, _summaries(25), executor_model="inkling-2-mini")
    assert sizes == [9, 9, 7]
    assert active["peak"] == 1
    assert digest.count("KEEP") == 3


def test_vault_rag_repeats_are_served_from_cycle_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from second_brain import tools, vault_rag
    from second_brain.mainw_forensics import clear_call_context

    searched: list[str] = []
    clear_call_context()
    monkeypatch.setattr(vault_rag, "search", lambda vault, query, k=8: searched.append(query) or [])
    monkeypatch.setattr(vault_rag, "format_hits", lambda hits: "no hits")
    monkeypatch.setattr(tools.config, "vault_root", lambda: tmp_path)
    with tools.vault_rag_cycle_cache():
        first = tools.tool_vault_rag("iMac Target Display")
        second = tools.tool_vault_rag("  imac   target display ")
    third = tools.tool_vault_rag("iMac Target Display")
    assert searched == ["iMac Target Display", "iMac Target Display"]
    assert first == "no hits"
    assert second.startswith("(repeat of an earlier vault_rag query")
    assert third == "no hits"


def test_agent_loop_failure_keeps_partial_trace() -> None:
    from second_brain import harness as harness_mod

    class _TimingOutAgent:
        def stream(self, payload: dict[str, Any], **_k: Any):
            call = {"name": "vault_rag", "args": {"query": "imac"}, "id": "c1"}
            yield {"messages": payload["messages"] + [AIMessage(content="", tool_calls=[call])]}
            yield {
                "messages": payload["messages"]
                + [AIMessage(content="", tool_calls=[call]), ToolMessage(content="Homelab/iMac.md", tool_call_id="c1")]
            }
            raise TimeoutError("Request timed out.")

    with patch.object(harness_mod, "create_agent", lambda **kw: _TimingOutAgent()):
        with patch.object(harness_mod, "make_chat_openai", return_value=MagicMock()):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                    out = harness_mod.run_agent_loop(
                        "ping",
                        model="inkling-2-mini",
                        max_steps=4,
                        enable_history=False,
                        enable_grounding=False,
                        agent_name="curate-research",
                    )
    assert out["ok"] is False
    assert [t["tool"] for t in out["trace"]] == ["vault_rag"]
    assert out["trace"][0]["result"] == "Homelab/iMac.md"


def test_agent_loop_deadline_stops_between_steps() -> None:
    from second_brain import harness as harness_mod

    class _SlowAgent:
        steps = 0

        def stream(self, payload: dict[str, Any], **_k: Any):
            while True:
                _SlowAgent.steps += 1
                yield {"messages": payload["messages"] + [HumanMessage(content=f"s{_SlowAgent.steps}")]}

    clock = iter(range(0, 10_000, 100))
    with patch.object(harness_mod, "create_agent", lambda **kw: _SlowAgent()):
        with patch.object(harness_mod, "make_chat_openai", return_value=MagicMock()):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.object(harness_mod.time, "monotonic", lambda: next(clock)):
                    with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                        out = harness_mod.run_agent_loop(
                            "ping",
                            model="inkling-2-mini",
                            max_steps=4,
                            enable_history=False,
                            enable_grounding=False,
                            agent_name="curate-research",
                            deadline_sec=300,
                        )
    assert out["ok"] is False
    assert "deadline" in out["error"]
    assert _SlowAgent.steps <= 4


def test_research_loop_does_not_raise_tool_turn_max_tokens() -> None:
    from second_brain import harness as harness_mod

    seen: dict[str, int] = {}

    class _DoneAgent:
        def stream(self, payload: dict[str, Any], **_k: Any):
            yield {"messages": payload["messages"] + [AIMessage(content="KEEP Raw/c00.md | t | Homelab | -")]}

    def fake_make(*_a: Any, **kw: Any):
        seen["max_tokens"] = int(kw.get("max_tokens") or 0)
        return MagicMock()

    with patch.object(harness_mod, "create_agent", lambda **kw: _DoneAgent()):
        with patch.object(harness_mod, "make_chat_openai", side_effect=fake_make):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                    harness_mod.run_agent_loop(
                        "cards decide this shard",
                        model="inkling-2-mini",
                        max_steps=4,
                        max_tokens=640,
                        enable_history=False,
                        enable_grounding=False,
                        agent_name="curate-research",
                    )
    assert 0 < seen["max_tokens"] <= 768


def test_research_timeouts_cover_3wide_inkling_prefill(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "pipeline_timeout_sec", lambda *_a, **_k: 300.0)
    monkeypatch.setattr(config, "pipeline_int", lambda name, key, default=0: 180 if key == "final_timeout_sec" else default)
    # Live 2026-12-19: 3-wide Inkling research prompt grew to 65365 chars and died at 300s.
    call = config.research_call_timeout_sec(input_chars=65_365, max_tokens=2048)
    shard = config.research_shard_timeout_sec()
    final = config.research_final_timeout_sec(input_chars=17_244, max_tokens=1536)
    assert call > 300
    assert shard > call
    assert final > 180


def test_vault_rag_drops_hits_already_seen_in_this_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from second_brain import tools, vault_rag
    from second_brain.mainw_forensics import clear_call_context

    clear_call_context()
    results = {
        "first": [{"path": "A.md", "heading": "x"}, {"path": "B.md", "heading": ""}],
        "rephrased": [{"path": "A.md", "heading": "x"}, {"path": "C.md", "heading": ""}],
        "again": [{"path": "B.md", "heading": ""}, {"path": "C.md", "heading": ""}],
    }
    monkeypatch.setattr(vault_rag, "search", lambda vault, query, k=8: results[query])
    monkeypatch.setattr(vault_rag, "format_hits", lambda hits: ",".join(h["path"] for h in hits))
    monkeypatch.setattr(tools.config, "vault_root", lambda: tmp_path)
    seen: set[str] = set()
    assert tools.tool_vault_rag("first", seen_hits=seen) == "A.md,B.md"
    second = tools.tool_vault_rag("rephrased", seen_hits=seen)
    assert second.startswith("C.md")
    assert "1 more hits omitted" in second
    assert tools.tool_vault_rag("again", seen_hits=seen).startswith("(vault_rag: no new notes")
    assert tools.tool_vault_rag("first") == "A.md,B.md"

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from second_brain import stop_flag


@pytest.fixture(autouse=True)
def _clear_stop() -> Any:
    stop_flag.clear_stop()
    yield
    stop_flag.clear_stop()


def test_second_signal_exits_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    exits: list[int] = []
    monkeypatch.setattr(stop_flag.os, "_exit", lambda code: exits.append(code))
    stop_flag.request_stop()
    assert stop_flag.stop_requested() and exits == []
    stop_flag.request_stop()
    assert exits == [143]


def test_rotate_refuses_after_stop(tmp_path: Path) -> None:
    from second_brain.model_broker import ModelBroker

    broker = ModelBroker(tmp_path, persist=True)
    broker.switch_active_model = MagicMock()  # type: ignore[method-assign]
    stop_flag.request_stop()
    with pytest.raises(stop_flag.StopRequested):
        broker.rotate_to("inkling-2-mini")
    broker.switch_active_model.assert_not_called()


def test_decisions_pretriage_stops_between_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import decisions_client
    from second_brain.pipelines import curation as cur

    asked: list[int] = []

    def fake_ask(state: str, questions: dict[str, Any], **_k: Any) -> dict[str, Any]:
        asked.append(len(questions))
        stop_flag.request_stop()
        return {"answers": {"a0": {"choice": "single_note"}}}

    monkeypatch.setattr(decisions_client, "decisions_enabled", lambda: True)
    monkeypatch.setattr(decisions_client, "decisions_mode", lambda: "chat_completions")
    monkeypatch.setattr(decisions_client, "ask_many", fake_ask)
    monkeypatch.setattr(cur, "_decisions_family_criteria", lambda: {"Homelab": "home lab"})
    summaries = [{"rel": f"Raw/{i}.md", "title": str(i)} for i in range(30)]
    out = cur.decisions_preclassify_raw_batch(summaries, force=True)
    assert len(asked) == 1
    assert [r["rel"] for r in out] == [s["rel"] for s in summaries]
    assert out[0]["decision_action_hint"] == "single_note"
    assert "decision_action_hint" not in out[-1]


@pytest.mark.parametrize(
    "usage,expected",
    [
        ({"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 960}, (900, 60, 960)),
        ({"prompt_tokens": 900, "total_tokens": 960}, (900, 60, 960)),
        ({"prompt_tokens": 900, "completion_tokens": 40, "total_tokens": 940}, (900, 40, 940)),
        ({"input_tokens": 10, "output_tokens": 5}, (10, 5, 15)),
    ],
)
def test_decisions_usage_completion_tokens(usage: dict[str, int], expected: tuple[int, int, int]) -> None:
    from second_brain.decisions_client import usage_tokens

    assert usage_tokens(usage) == expected


def test_planner_context_reset_drops_previous_phase() -> None:
    from second_brain.mainw_forensics import set_call_context, snapshot_call_context
    from second_brain.pipelines.hybrid_orchestrate import _reset_planner_context

    set_call_context(phase="curate-decide", command="curate-raw", title="old", dest_rel="Homelab/x.md")
    _reset_planner_context()
    snap = snapshot_call_context()
    assert snap["phase"] == "hybrid-planner"
    assert snap["command"] == "orchestrate-hybrid"
    assert snap["extra"] == {}


def test_fallback_plan_keeps_planner_max_items() -> None:
    from second_brain.pipelines.hybrid_orchestrate import HybridPlan, _carry_planner_items

    fallback = HybridPlan("run", "curate-raw", "curate_and_group_raw", 35, 8, "fallback")
    assert _carry_planner_items(fallback, {"curate-raw": 5}).max_items == 5
    assert _carry_planner_items(fallback, {"wiki-write": 3}).max_items == 8
    planned = HybridPlan("run", "curate-raw", "planner", 35, 7, "configured")
    assert _carry_planner_items(planned, {"curate-raw": 5}).max_items == 7


def test_agent_steps_are_logged_live_with_args_and_result_size(caplog: pytest.LogCaptureFixture) -> None:
    from second_brain import harness as harness_mod

    call = {"name": "vault_rag", "args": {"query": "imac target display"}, "id": "c1"}

    class _Agent:
        def stream(self, payload: dict[str, Any], **_k: Any):
            base = payload["messages"]
            yield {"messages": base + [AIMessage(content="", tool_calls=[call])]}
            raise TimeoutError("cut")

    caplog.set_level(logging.INFO, logger="second_brain.harness")
    with patch.object(harness_mod, "create_agent", lambda **kw: _Agent()):
        with patch.object(harness_mod, "make_chat_openai", return_value=MagicMock()):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                    harness_mod.run_agent_loop(
                        "ping", model="m", max_steps=2, enable_history=False, enable_grounding=False,
                        agent_name="curate-research",
                    )
    lines = [r.getMessage() for r in caplog.records if "[agent-step]" in r.getMessage()]
    assert any("vault_rag" in line and "imac target display" in line for line in lines)

    class _Agent2:
        def stream(self, payload: dict[str, Any], **_k: Any):
            base = payload["messages"]
            first = base + [AIMessage(content="", tool_calls=[call])]
            yield {"messages": first}
            yield {"messages": first + [ToolMessage(content="x" * 1234, tool_call_id="c1", name="vault_rag")]}
            yield {"messages": first + [ToolMessage(content="x" * 1234, tool_call_id="c1", name="vault_rag"), AIMessage(content="done")]}

    caplog.clear()
    with patch.object(harness_mod, "create_agent", lambda **kw: _Agent2()):
        with patch.object(harness_mod, "make_chat_openai", return_value=MagicMock()):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                    harness_mod.run_agent_loop(
                        "ping", model="m", max_steps=2, enable_history=False, enable_grounding=False,
                        agent_name="curate-research", max_continuations=0,
                    )
    lines = [r.getMessage() for r in caplog.records if "[agent-step]" in r.getMessage()]
    assert any("result" in line and "chars=1234" in line for line in lines)
    assert sum("imac target display" in line for line in lines) == 1


def test_planner_prompt_teaches_set_reasoning() -> None:
    from second_brain import config

    prompt = config.load_prompt("orchestrate_plan.md", "")
    assert "set_reasoning" in prompt
    assert 'level="low"' in prompt and 'level="high"' in prompt

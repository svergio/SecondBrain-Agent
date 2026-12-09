from __future__ import annotations

import os
from typing import Any
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

os.environ.setdefault("HEADROOM_OFFLINE", "1")
os.environ.setdefault("SECOND_BRAIN_HEADROOM", "0")


class _ToolableFake(FakeMessagesListChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any):  # noqa: ANN401
        return self


def test_run_agent_loop_executes_forced_tool_call() -> None:
    """Scripted LLM emits tool_calls → harness must run the tool (not just log)."""
    from second_brain import harness as harness_mod

    calls: list[str] = []

    @tool
    def ping_tool(x: str = "ok") -> str:
        """Return a pong marker; must be invoked by the agent loop."""
        calls.append(x)
        return f"pong:{x}"

    fake = _ToolableFake(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"id": "c1", "name": "ping_tool", "args": {"x": "force"}}],
                additional_kwargs={"reasoning_content": "need ping_tool"},
            ),
            AIMessage(content="done after tool"),
        ]
    )

    with patch.object(harness_mod, "make_chat_openai", return_value=fake):
        with patch.object(harness_mod, "prepend_grounding", side_effect=lambda t, **_k: t):
            out = harness_mod.run_agent_loop(
                "Call ping_tool then finish.",
                model="inkling-2-mini",
                max_steps=4,
                enable_history=False,
                enable_grounding=False,
                include_tools=set(),
                extra_tools=[ping_tool],
                agent_name="tool-smoke",
                thinking=True,
            )

    assert out.get("ok") is True, out.get("error")
    assert calls == ["force"], calls
    tools = [e.get("tool") for e in (out.get("trace") or []) if e.get("tool")]
    assert "ping_tool" in tools
    assert "done after tool" in str(out.get("answer") or "")
    # reasoning from tool round should surface in trace
    reasoned = [e for e in (out.get("trace") or []) if e.get("tool") == "ping_tool"]
    assert reasoned and "need ping_tool" in str(reasoned[0].get("reasoning") or "")

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

os.environ.setdefault("HEADROOM_OFFLINE", "1")
os.environ.setdefault("SECOND_BRAIN_HEADROOM", "1")


def test_tool_budget_middleware_soft_landing() -> None:
    from second_brain.harness import TOOL_BUDGET_LANDING_MSG, ToolBudgetMiddleware

    counter = {"n": 0}
    mw = ToolBudgetMiddleware(max_tool_steps=2, counter=counter)
    base_msgs = [
        HumanMessage(content="find related notes"),
        AIMessage(
            content="",
            tool_calls=[{"id": "c1", "name": "vault_rag", "args": {"query": "homelab"}}],
        ),
        ToolMessage(content="Homelab/_HOME.md: zerotier", tool_call_id="c1"),
        AIMessage(
            content="",
            tool_calls=[{"id": "c2", "name": "obsidian_search", "args": {"query": "zerotier"}}],
        ),
        ToolMessage(content="Homelab/Zerotier.md", tool_call_id="c2"),
    ]
    fake_tools: list[Any] = [{"type": "function", "function": {"name": "vault_rag"}}]
    model = FakeListChatModel(responses=["final"])
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["tools"] = list(request.tools or [])
        captured["messages"] = list(request.messages or [])
        captured["tool_choice"] = request.tool_choice
        return ModelResponse(result=[AIMessage(content="final from tools")])

    counter["n"] = 1
    under = ModelRequest(model=model, messages=list(base_msgs), tools=list(fake_tools))
    mw.wrap_model_call(under, handler)
    assert captured["tools"] == fake_tools
    assert not any(
        isinstance(m, HumanMessage) and TOOL_BUDGET_LANDING_MSG in str(m.content)
        for m in captured["messages"]
    )

    counter["n"] = 2
    over = ModelRequest(model=model, messages=list(base_msgs), tools=list(fake_tools))
    mw.wrap_model_call(over, handler)
    assert captured["tools"] == []
    assert captured["tool_choice"] == "none"
    tool_ids = [getattr(m, "tool_call_id", None) for m in captured["messages"] if isinstance(m, ToolMessage)]
    assert "c1" in tool_ids and "c2" in tool_ids
    assert isinstance(captured["messages"][-1], HumanMessage)
    assert TOOL_BUDGET_LANDING_MSG in str(captured["messages"][-1].content)


def test_offline_skips_double_compress_fallback() -> None:
    from second_brain import context_compress as cc

    calls: list[str] = []

    class _FakeResult:
        def __init__(self, messages: list[Any], before: int, after: int) -> None:
            self.messages = messages
            self.tokens_before = before
            self.tokens_after = after

    def fake_compress(messages, **kwargs):
        mode = str(kwargs.get("mode") or "")
        calls.append(mode)
        return _FakeResult(messages, before=3000, after=3000)

    msgs = [{"role": "user", "content": "x" * 100}]
    with patch.dict(os.environ, {"HEADROOM_OFFLINE": "1"}, clear=False):
        with patch("headroom.compress", fake_compress):
            out, before, after = cc.compress_openai_messages(
                msgs,
                model="gpt-4o",
                model_limit=200_000,
                protect_recent=2,
                mode="agent",
            )
    assert before == 3000 and after == 3000
    assert out == msgs
    assert calls == ["agent"]


def test_compress_preserves_tool_call_id() -> None:
    from second_brain.context_compress import compress_lc_messages

    fat = "\n".join(f"INFO step {i} ok" for i in range(500)) + "\nFATAL disk full"
    messages = [
        HumanMessage(content="What failed?"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call_logs_1", "name": "run_shell", "args": {"command": "tail log"}}],
        ),
        ToolMessage(content=fat, tool_call_id="call_logs_1"),
        HumanMessage(content="summarize"),
        AIMessage(content="still looking"),
        ToolMessage(content=fat + "\nmore", tool_call_id="call_logs_1"),
    ]
    out, before, after = compress_lc_messages(
        messages,
        model="gpt-4o",
        model_limit=200_000,
        protect_recent=2,
    )
    assert before > 0
    ids = [getattr(m, "tool_call_id", None) for m in out if isinstance(m, ToolMessage)]
    assert "call_logs_1" in ids
    # Offline agent mode skips chat crush fallback (no ModernBERT spam); may be lossless.
    assert after <= before


def test_session_history_roundtrip(tmp_path: Path) -> None:
    from second_brain.agent_session import append_session_turn, load_session_messages

    vault = tmp_path
    (vault / "Raw" / "_machine").mkdir(parents=True)
    msgs = [
        HumanMessage(content="hello vault"),
        AIMessage(content="noted Homelab/_HOME"),
    ]
    append_session_turn("unit-test-sess", msgs, vault=vault, meta={"t": 1})
    append_session_turn(
        "unit-test-sess",
        [HumanMessage(content="second"), AIMessage(content="ok")],
        vault=vault,
    )
    loaded = load_session_messages("unit-test-sess", vault=vault, max_chars=50_000)
    assert len(loaded) >= 2
    texts = [str(getattr(m, "content", "")) for m in loaded]
    assert any("hello vault" in t for t in texts)
    assert any("second" in t for t in texts)


def test_build_tools_includes_new_organs() -> None:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    names = {getattr(t, "name", "") for t in build_tools(SequentialThinkingSession())}
    for required in ("vault_grep", "calendar_now", "vision_peek", "scrape_site", "vault_rag"):
        assert required in names


def test_delegate_tool_only_when_enabled() -> None:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    class _FakeBroker:
        pass

    off = {getattr(t, "name", "") for t in build_tools(SequentialThinkingSession())}
    assert "delegate_to_inkling" not in off
    on = {
        getattr(t, "name", "")
        for t in build_tools(
            SequentialThinkingSession(),
            broker=_FakeBroker(),
            enable_delegate=True,
            parent_model="qwen4-35b-iq2",
        )
    }
    assert "delegate_to_inkling" in on


def test_guess_families_only() -> None:
    from second_brain.vault_grounding import guess_families

    assert "Homelab" in guess_families("проверь Homelab network notes")


def test_delegate_forensics_rotate_sequence(tmp_path: Path) -> None:
    """Fake broker: rotate inkling → subloop → rotate back; forensics kinds recorded."""
    from second_brain import model_broker as mb
    import second_brain.harness as harness

    events: list[str] = []
    rotates: list[str] = []

    class FakeBroker:
        def rotate_to(self, target_model: str, **kwargs):
            rotates.append(target_model)
            return {
                "ok": True,
                "to": target_model,
                "from": rotates[-2] if len(rotates) > 1 else "",
                "via": "fake",
            }

    def fake_loop(task, **kwargs):
        assert kwargs.get("model") == "inkling-2-mini"
        assert "delegate_to_inkling" not in (kwargs.get("include_tools") or set())
        return {"ok": True, "answer": f"found:{task}", "steps": 2, "trace": [{"tool": "web_search"}]}

    def fake_log(kind: str, **fields):
        events.append(kind)

    orig_loop = harness.run_agent_loop
    orig_log = mb.log_event
    harness.run_agent_loop = fake_loop  # type: ignore[assignment]
    mb.log_event = fake_log  # type: ignore[assignment]
    try:
        out = mb.run_inkling_delegate(
            FakeBroker(),  # type: ignore[arg-type]
            "google zerotier",
            return_model="qwen4-35b-iq2",
            inkling_model="inkling-2-mini",
        )
    finally:
        harness.run_agent_loop = orig_loop  # type: ignore[assignment]
        mb.log_event = orig_log  # type: ignore[assignment]
    assert "found:google zerotier" in out
    assert rotates == ["inkling-2-mini", "qwen4-35b-iq2"]
    assert "delegate_inkling" in events


if __name__ == "__main__":
    import tempfile

    test_tool_budget_middleware_soft_landing()
    test_offline_skips_double_compress_fallback()
    test_compress_preserves_tool_call_id()
    test_build_tools_includes_new_organs()
    test_delegate_tool_only_when_enabled()
    test_guess_families_only()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        test_session_history_roundtrip(root)
        test_delegate_forensics_rotate_sequence(root)
    print("ok")

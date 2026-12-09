from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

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

    # Over budget WITH tool history: keep tool schemas, force tool_choice=none.
    counter["n"] = 2
    over = ModelRequest(model=model, messages=list(base_msgs), tools=list(fake_tools))
    mw.wrap_model_call(over, handler)
    assert captured["tools"] == fake_tools
    assert captured["tool_choice"] == "none"
    tool_ids = [getattr(m, "tool_call_id", None) for m in captured["messages"] if isinstance(m, ToolMessage)]
    assert "c1" in tool_ids and "c2" in tool_ids
    assert isinstance(captured["messages"][-1], HumanMessage)
    assert TOOL_BUDGET_LANDING_MSG in str(captured["messages"][-1].content)


def test_tool_budget_keeps_schemas_without_tool_history() -> None:
    from second_brain.harness import TOOL_BUDGET_LANDING_MSG, ToolBudgetMiddleware

    counter = {"n": 2}
    mw = ToolBudgetMiddleware(max_tool_steps=2, counter=counter)
    fake_tools: list[Any] = [{"type": "function", "function": {"name": "vault_rag"}}]
    model = FakeListChatModel(responses=["final"])
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["tools"] = list(request.tools or [])
        captured["tool_choice"] = request.tool_choice
        captured["messages"] = list(request.messages or [])
        return ModelResponse(result=[AIMessage(content="done")])

    req = ModelRequest(
        model=model,
        messages=[HumanMessage(content="no tools yet")],
        tools=list(fake_tools),
    )
    mw.wrap_model_call(req, handler)
    assert captured["tools"] == fake_tools
    assert captured["tool_choice"] == "none"
    assert TOOL_BUDGET_LANDING_MSG in str(captured["messages"][-1].content)


def test_tool_budget_strips_aimessage_name() -> None:
    from second_brain.harness import ToolBudgetMiddleware

    counter = {"n": 0}
    mw = ToolBudgetMiddleware(max_tool_steps=5, counter=counter)
    model = FakeListChatModel(responses=["ok"])
    named = AIMessage(
        content="",
        name="delegate-inkling",
        tool_calls=[{"id": "c1", "name": "web_search", "args": {"query": "x"}}],
    )
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["messages"] = list(request.messages or [])
        return ModelResponse(result=[AIMessage(content="ok")])

    req = ModelRequest(
        model=model,
        messages=[HumanMessage(content="search"), named, ToolMessage(content="hit", tool_call_id="c1")],
        tools=[],
    )
    mw.wrap_model_call(req, handler)
    ai_msgs = [m for m in captured["messages"] if isinstance(m, AIMessage)]
    assert ai_msgs
    assert getattr(ai_msgs[0], "name", None) in (None, "")


def test_run_agent_loop_create_agent_has_no_name() -> None:
    """create_agent must not stamp name= (AIMessage.name breaks inkling Jinja)."""
    from second_brain import harness as harness_mod

    captured: dict[str, Any] = {}

    class _FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": [AIMessage(content="hello from fake agent")]}

    def fake_create_agent(**kwargs):
        captured["kwargs"] = kwargs
        return _FakeAgent()

    with patch.object(harness_mod, "create_agent", fake_create_agent):
        with patch.object(harness_mod, "make_chat_openai", return_value=MagicMock()):
            with patch.object(harness_mod, "build_tools", return_value=[]):
                with patch.object(harness_mod, "prepend_grounding", side_effect=lambda t, **_k: t):
                    with patch.dict(os.environ, {"SECOND_BRAIN_HEADROOM": "0"}, clear=False):
                        out = harness_mod.run_agent_loop(
                            "ping",
                            model="inkling-2-mini",
                            max_steps=2,
                            enable_history=False,
                            enable_grounding=False,
                            agent_name="delegate-inkling",
                        )
    assert out.get("ok") is True
    assert "name" not in captured["kwargs"]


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
    assert after <= before


def test_compress_strips_aimessage_name() -> None:
    from second_brain.context_compress import compress_lc_messages

    messages = [
        HumanMessage(content="hi"),
        AIMessage(content="yo", name="delegate-inkling"),
    ]
    out, _before, _after = compress_lc_messages(
        messages,
        model="gpt-4o",
        model_limit=200_000,
        protect_recent=2,
    )
    for m in out:
        if isinstance(m, AIMessage):
            assert getattr(m, "name", None) in (None, "")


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
    for required in ("vault_grep", "calendar_now", "vision_peek", "scrape_site", "vault_rag", "obsidian_patch"):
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
        assert kwargs.get("enable_grounding") is False
        # research_ok requires answer >= 80 chars
        dossier = (
            "## Domain & Technical Terminology\nzerotier\n"
            "## Verified Findings\n[E1] https://example.com — ZeroTier overlay\n"
            "## COULD_NOT_VERIFY\nnone\n"
        )
        assert len(dossier) >= 80
        return {
            "ok": True,
            "answer": dossier,
            "steps": 2,
            "trace": [{"tool": "web_search"}, {"tool": "scrape_site"}],
        }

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
    assert "zerotier" in out.lower() or "ZeroTier" in out
    assert rotates == ["inkling-2-mini", "qwen4-35b-iq2"]
    assert "delegate_inkling" in events


def test_run_inkling_delegate_deep_search_contract(tmp_path: Path) -> None:
    from second_brain import model_broker as mb
    import second_brain.harness as harness

    captured: dict[str, Any] = {}

    class FakeBroker:
        def rotate_to(self, target_model: str, **kwargs):
            return {"ok": True, "to": target_model, "from": "qwen", "via": "fake"}

    def fake_loop(task, **kwargs):
        captured.update(kwargs)
        captured["task"] = task
        body = "x" * 120
        return {"ok": True, "answer": body, "steps": 3, "trace": [{"tool": "web_search"}] * 12}

    orig_loop = harness.run_agent_loop
    harness.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        mb.run_inkling_delegate(
            FakeBroker(),  # type: ignore[arg-type]
            "research redis streams",
            max_steps=24,
        )
    finally:
        harness.run_agent_loop = orig_loop  # type: ignore[assignment]

    assert captured.get("enable_grounding") is False
    assert captured.get("enable_delegate") is False
    assert captured.get("max_steps") == 24
    tools = set(captured.get("include_tools") or [])
    assert tools == set(mb.DELEGATE_INKLING_TOOLS)
    assert {"sequentialthinking", "web_search", "fetch_url", "scrape_site", "calendar_now"} <= tools
    assert {"duckdb_query", "jupyter_exec", "todowrite", "todoread"} <= tools
    assert "vault_rag" not in tools
    assert "vault_rag" not in tools
    prompt = str(captured.get("system_prompt") or "")
    assert "Research Dossier" in prompt or "DeepSearch" in prompt or "dossier" in prompt.lower()
    assert "vault_rag" not in prompt.lower() or "open-web" in prompt.lower() or "web" in prompt.lower()


def test_run_inkling_delegate_allows_max_steps_above_8() -> None:
    from second_brain import model_broker as mb
    import second_brain.harness as harness

    seen_steps: list[int] = []

    class FakeBroker:
        def rotate_to(self, target_model: str, **kwargs):
            return {"ok": True, "to": target_model, "from": "qwen", "via": "fake"}

    def fake_loop(task, **kwargs):
        seen_steps.append(int(kwargs.get("max_steps") or 0))
        return {"ok": True, "answer": "y" * 100, "steps": 1, "trace": []}

    orig = harness.run_agent_loop
    harness.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        mb.run_inkling_delegate(FakeBroker(), "deep dive", max_steps=40)  # type: ignore[arg-type]
        mb.run_inkling_delegate(FakeBroker(), "deep dive", max_steps=99)  # type: ignore[arg-type]
    finally:
        harness.run_agent_loop = orig  # type: ignore[assignment]
    assert seen_steps[0] == 40
    assert seen_steps[1] == 40  # hard ceiling, not 8


def test_gc_turn_drops_dupes_without_rewriting_bodies() -> None:
    from second_brain.context_compress import gc_turn_messages

    fat = "payload-" + ("x" * 400)
    msgs = [
        HumanMessage(content="start"),
        AIMessage(content="", tool_calls=[{"id": "a", "name": "vault_rag", "args": {}}]),
        ToolMessage(content=fat, tool_call_id="a", name="vault_rag"),
        AIMessage(content="", tool_calls=[{"id": "b", "name": "vault_rag", "args": {}}]),
        ToolMessage(content=fat, tool_call_id="b", name="vault_rag"),
        AIMessage(content="tail"),
        HumanMessage(content="more"),
        AIMessage(content="end"),
    ]
    once = gc_turn_messages(msgs, protect_recent=2)
    # oldest duplicate dropped; surviving tool body unchanged
    tools = [m for m in once if isinstance(m, ToolMessage)]
    assert len(tools) == 1
    assert tools[0].content == fat
    assert "[GC:" not in tools[0].content

    grown = once + [
        AIMessage(content="", tool_calls=[{"id": "c", "name": "obsidian_get", "args": {}}]),
        ToolMessage(content="other", tool_call_id="c", name="obsidian_get"),
    ]
    twice = gc_turn_messages(grown, protect_recent=2)
    kept = [m for m in twice if isinstance(m, ToolMessage) and m.content == fat]
    assert kept
    assert kept[0].content == fat


def test_gc_drop_from_head_preserves_tail_bodies() -> None:
    from second_brain.context_compress import _drop_from_head

    msgs = [
        HumanMessage(content="old1"),
        ToolMessage(content="keep-body-a", tool_call_id="1"),
        HumanMessage(content="old2"),
        ToolMessage(content="keep-body-b", tool_call_id="2"),
        HumanMessage(content="recent"),
        AIMessage(content="tail"),
    ]
    out = _drop_from_head(msgs, protect_recent=2, drop_n=3)
    assert len(out) == 3
    assert isinstance(out[0], ToolMessage)
    assert out[0].content == "keep-body-b"
    assert out[-1].content == "tail"


def test_compress_does_not_mid_stub_tool_bodies() -> None:
    from second_brain import context_compress as cc

    class _FakeResult:
        def __init__(self, messages: list[Any], before: int, after: int) -> None:
            self.messages = messages
            self.tokens_before = before
            self.tokens_after = after

    fat = "Z" * 5000
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t"}}]},
        {"role": "tool", "content": fat, "tool_call_id": "1"},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "ok"},
    ]

    def fake_compress(messages, **kwargs):
        return _FakeResult(messages, before=8000, after=7900)

    with patch("headroom.compress", fake_compress):
        out, _b, _a = cc.compress_openai_messages(
            msgs,
            model="gpt-4o",
            model_limit=2000,
            protect_recent=2,
            mode="agent",
        )
    tool_bodies = [m["content"] for m in out if isinstance(m, dict) and m.get("role") == "tool"]
    assert all("[tool output compacted]" not in c for c in tool_bodies)
    assert all("[GC:" not in c for c in tool_bodies)


if __name__ == "__main__":
    import tempfile

    test_tool_budget_middleware_soft_landing()
    test_tool_budget_strips_empty_tools_without_tool_history()
    test_tool_budget_strips_aimessage_name()
    test_offline_skips_double_compress_fallback()
    test_compress_preserves_tool_call_id()
    test_build_tools_includes_new_organs()
    test_delegate_tool_only_when_enabled()
    test_guess_families_only()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        test_session_history_roundtrip(root)
        test_delegate_forensics_rotate_sequence(root)
        test_run_inkling_delegate_deep_search_contract(root)
        test_run_inkling_delegate_allows_max_steps_above_8()
    print("ok")

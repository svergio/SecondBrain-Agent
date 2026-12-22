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
        def stream(self, *_a, **_k):
            yield {"messages": [AIMessage(content="hello from fake agent")]}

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
    assert {"python_calc", "todowrite", "todoread"} <= tools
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


def test_gc_turn_compacts_dupes_without_deleting() -> None:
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
    # Both ToolMessages kept (no orphan tool_call_id); later duplicate compacted so the prefix stays cached
    tools = [m for m in once if isinstance(m, ToolMessage)]
    assert len(tools) == 2
    assert tools[0].tool_call_id == "a"
    assert tools[0].content == fat
    assert tools[1].tool_call_id == "b"
    assert tools[1].content == "[gc: duplicate tool output omitted]"

    grown = once + [
        AIMessage(content="", tool_calls=[{"id": "c", "name": "obsidian_get", "args": {}}]),
        ToolMessage(content="other", tool_call_id="c", name="obsidian_get"),
    ]
    twice = gc_turn_messages(grown, protect_recent=2)
    ids = {getattr(m, "tool_call_id", None) for m in twice if isinstance(m, ToolMessage)}
    assert ids == {"a", "b", "c"}
    kept_fat = [m for m in twice if isinstance(m, ToolMessage) and m.content == fat]
    assert kept_fat
    assert kept_fat[0].tool_call_id == "a"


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


def test_resolve_thinking_for_write_and_subagents() -> None:
    from second_brain.harness import _resolve_thinking

    with patch.dict(os.environ, {"SECOND_BRAIN_AGENT_THINKING": ""}, clear=False):
        for name in (
            "curate-write",
            "wiki-write",
            "thought-write",
            "delegate-inkling",
            "delegate-inkling-vault",
            "family-heal",
        ):
            assert _resolve_thinking(name, None) is True, name
        assert _resolve_thinking("unknown-agent", None) is False
        assert _resolve_thinking("curate-write", False) is False
        assert _resolve_thinking("unknown-agent", True) is True


def test_resolve_thinking_per_agent_off_list() -> None:
    from second_brain.harness import _resolve_thinking

    env = {"SECOND_BRAIN_AGENT_THINKING": "", "SECOND_BRAIN_NO_THINKING_AGENTS": "curate-write, wiki-write"}
    with patch.dict(os.environ, env, clear=False):
        assert _resolve_thinking("curate-write", None) is False
        assert _resolve_thinking("wiki-write", None) is False
        assert _resolve_thinking("curate-decide", None) is True
        assert _resolve_thinking("curate-write", True) is True


def test_prior_reasoning_injected_in_tool_budget_middleware() -> None:
    from second_brain.harness import ToolBudgetMiddleware

    counter = {"n": 0}
    mw = ToolBudgetMiddleware(max_tool_steps=5, counter=counter)
    model = FakeListChatModel(responses=["ok"])
    ai = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "I should search the vault first for ZeroTier."},
        tool_calls=[{"id": "c1", "name": "vault_rag", "args": {"query": "zerotier"}}],
    )
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["messages"] = list(request.messages or [])
        return ModelResponse(result=[AIMessage(content="ok")])

    req = ModelRequest(
        model=model,
        messages=[
            HumanMessage(content="find zerotier"),
            ai,
            ToolMessage(content="Homelab/Zerotier.md", tool_call_id="c1"),
        ],
        tools=[],
    )
    mw.wrap_model_call(req, handler)
    ai_out = next(m for m in captured["messages"] if isinstance(m, AIMessage))
    text = str(ai_out.content)
    assert "[Prior reasoning]:" in text
    assert "search the vault" in text

    # Idempotent: do not double-inject
    mw.wrap_model_call(
        ModelRequest(model=model, messages=list(captured["messages"]), tools=[]),
        handler,
    )
    ai2 = next(m for m in captured["messages"] if isinstance(m, AIMessage))
    assert str(ai2.content).count("[Prior reasoning]:") == 1


def test_build_continuation_prompt_includes_tail_and_missing() -> None:
    from second_brain.harness import build_continuation_prompt

    written = "# Title\n\n## Done\nbody\n\n## Partial\n" + ("x" * 700) + "\n```python\nprint(1)\n"
    prompt = build_continuation_prompt(
        written,
        missing_headings=["## Install", "### CLI"],
        unclosed_fence=True,
    )
    assert "ALREADY_WRITTEN_HEADINGS:" in prompt
    assert "## Done" in prompt
    assert "<written_tail>" in prompt
    assert "</written_tail>" in prompt
    assert "REMAINING_REQUIRED_HEADINGS:" in prompt
    assert "## Install" in prompt
    assert "UNCLOSED_FENCE" in prompt
    assert "Do NOT apologize" in prompt or "no apology" in prompt.casefold() or "Do NOT" in prompt


def test_continue_truncated_on_length_and_missing_headings() -> None:
    from second_brain import harness as harness_mod

    partial = "# Note\n\n## Intro\nhello\n\n"
    first = AIMessage(
        content=partial,
        response_metadata={"finish_reason": "length"},
    )
    cont_piece = AIMessage(
        content="## Install\nsteps\n",
        response_metadata={"finish_reason": "stop"},
    )

    class _FakeLLM:
        def __init__(self) -> None:
            self.calls = 0

        def invoke(self, _msgs):
            self.calls += 1
            return cont_piece

    llm = _FakeLLM()
    with patch.object(harness_mod, "_continuation_llm", side_effect=lambda llm, **_k: llm):
        out, msgs = harness_mod._continue_truncated_answer(
            llm=llm,
            messages=[HumanMessage(content="write"), first],
            max_continuations=2,
            required_headings=["## Install"],
            model="fake-model",
        )
    assert "## Install" in out
    assert llm.calls >= 1
    assert any(isinstance(m, HumanMessage) and "written_tail" in str(m.content) for m in msgs)

    # Unclosed fence triggers even when finish_reason=stop
    open_fence = AIMessage(
        content="# Note\n\n```bash\necho hi\n",
        response_metadata={"finish_reason": "stop"},
    )
    close_piece = AIMessage(
        content="```\n\n## Done\nok\n",
        response_metadata={"finish_reason": "stop"},
    )

    class _FakeLLM2:
        def invoke(self, _msgs):
            return close_piece

    with patch.object(harness_mod, "_continuation_llm", side_effect=lambda llm, **_k: llm):
        out2, _ = harness_mod._continue_truncated_answer(
            llm=_FakeLLM2(),
            messages=[HumanMessage(content="write"), open_fence],
            max_continuations=1,
            required_headings=None,
            model="fake-model",
        )
    assert "```" in out2
    assert out2.count("```") % 2 == 0


def test_continue_on_missing_headings_when_draft_has_title() -> None:
    from second_brain import harness as harness_mod

    draft = AIMessage(
        content="# Only Title\n\n## Intro\ntext\n",
        response_metadata={"finish_reason": "stop"},
    )
    more = AIMessage(
        content="\n## Install\ndone\n",
        response_metadata={"finish_reason": "stop"},
    )

    class _FakeLLM:
        def invoke(self, _msgs):
            return more

    with patch.object(harness_mod, "_continuation_llm", side_effect=lambda llm, **_k: llm):
        out, _ = harness_mod._continue_truncated_answer(
            llm=_FakeLLM(),
            messages=[HumanMessage(content="write"), draft],
            max_continuations=1,
            required_headings=["## Install"],
            model="fake",
        )
    assert "## Install" in out


def test_continuation_that_restarts_the_document_replaces_the_draft() -> None:
    from second_brain import harness as harness_mod

    draft = AIMessage(
        content='---\ntitle: "Tool"\n---\n# Tool\n\n## Содержание\nold\n',
        response_metadata={"finish_reason": "stop"},
    )
    rewrite = '---\ntitle: "Tool"\n---\n\n# Tool\n\n## Суть\nnew\n\n## Содержание\nnew\n'

    class _FakeLLM:
        def invoke(self, _msgs):
            return AIMessage(content=rewrite, response_metadata={"finish_reason": "stop"})

    with patch.object(harness_mod, "_continuation_llm", side_effect=lambda llm, **_k: llm):
        out, _ = harness_mod._continue_truncated_answer(
            llm=_FakeLLM(),
            messages=[HumanMessage(content="write"), draft],
            max_continuations=2,
            required_headings=["## Суть", "## Содержание"],
            model="fake",
        )
    assert "old" not in out and "## Суть\nnew" in out
    assert out.count("title:") == 1 and out.count("# Tool") == 1


def _openai_tool_pairs_ok(messages: list[dict[str, Any]]) -> bool:
    """No orphan tool msg without a preceding assistant tool_calls in the kept window."""
    pending = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            pending = len(m["tool_calls"]) if isinstance(m["tool_calls"], list) else 1
        elif role == "tool":
            if pending <= 0:
                return False
            pending -= 1
        else:
            if pending > 0:
                return False
    return pending == 0


def test_gc_and_compress_never_orphan_tool_messages() -> None:
    from second_brain import context_compress as cc

    fat = "Z" * 3000
    lc = [
        HumanMessage(content="q1"),
        AIMessage(content="", tool_calls=[{"id": "1", "name": "t", "args": {}}]),
        ToolMessage(content=fat, tool_call_id="1", name="t"),
        HumanMessage(content="q2"),
        AIMessage(content="", tool_calls=[{"id": "2", "name": "t", "args": {}}]),
        ToolMessage(content=fat, tool_call_id="2", name="t"),
        HumanMessage(content="q3"),
        AIMessage(content="", tool_calls=[{"id": "3", "name": "t", "args": {}}]),
        ToolMessage(content="TOOL_ERROR boom", tool_call_id="3", name="t"),
        HumanMessage(content="recent"),
        AIMessage(content="tail"),
    ]
    gced = cc.gc_turn_messages(lc, protect_recent=2)
    call_ids = {getattr(m, "tool_call_id", None) for m in gced if isinstance(m, ToolMessage)}
    assert call_ids == {"1", "2", "3"}
    err = next(m for m in gced if isinstance(m, ToolMessage) and m.tool_call_id == "3")
    assert err.content == "[gc: tool error compacted]"

    class _FakeResult:
        def __init__(self, messages: list[Any], before: int, after: int) -> None:
            self.messages = messages
            self.tokens_before = before
            self.tokens_after = after

    oa = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t"}}],
        },
        {"role": "tool", "content": fat, "tool_call_id": "1"},
        {"role": "user", "content": "next"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "2", "type": "function", "function": {"name": "t"}}],
        },
        {"role": "tool", "content": fat, "tool_call_id": "2"},
        {"role": "user", "content": "recent"},
        {"role": "assistant", "content": "ok"},
    ]

    def fake_compress(messages, **kwargs):
        return _FakeResult(messages, before=9000, after=8800)

    with patch("headroom.compress", fake_compress):
        out, _b, _a = cc.compress_openai_messages(
            oa,
            model="gpt-4o",
            model_limit=2000,
            protect_recent=2,
            mode="agent",
        )
    assert _openai_tool_pairs_ok(out)


def test_summarize_aligns_cutoff_away_from_tool_midgroup() -> None:
    from second_brain import context_compress as cc
    import second_brain.config as sb_config

    msgs = [
        {"role": "user", "content": "old " + ("x" * 500)},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t"}}],
        },
        {"role": "tool", "content": "tool-body " + ("y" * 500), "tool_call_id": "1"},
        {"role": "user", "content": "keep-me"},
        {"role": "assistant", "content": "recent"},
    ]
    # protect_recent=3 would raw-cut at index 2 (tool) without alignment
    aligned = cc._align_openai_turn_boundary(msgs, 2)
    assert aligned == 3
    assert not _openai_is_orphan_at(msgs, aligned)

    summary_body = "- goal\n- findings\n- paths\n- todos open\n" + ("z" * 40)

    class _SumLLM:
        def invoke(self, _msgs):
            return AIMessage(content=summary_body)

    with patch.object(cc, "headroom_model_limit", return_value=100):
        with patch.object(sb_config, "context_summarize_enabled_default", return_value=True):
            with patch.object(sb_config, "context_summarize_ratio_default", return_value=0.01):
                with patch.object(sb_config, "context_summarize_protect_default", return_value=3):
                    with patch.object(sb_config, "decision_model", return_value="fake"):
                        with patch.object(sb_config, "default_model", return_value="fake"):
                            with patch.object(sb_config, "context_summarize_max_tokens_default", return_value=256):
                                with patch.object(sb_config, "provider_timeout_sec", return_value=30):
                                    with patch("second_brain.llm.make_chat_openai", return_value=_SumLLM()):
                                        with patch(
                                            "second_brain.llm.extract_message_text",
                                            return_value=summary_body,
                                        ):
                                            out, did = cc.summarize_openai_prefix(
                                                msgs,
                                                protect_recent=3,
                                                model_limit=100,
                                                force=True,
                                            )
    assert did is True
    # recent must not start with orphan tool
    assert out[0]["role"] == "user"
    assert any("[Context summary]" in str(m.get("content") or "") for m in out[:2])
    assert _openai_tool_pairs_ok(out[2:]) or all(m.get("role") != "tool" for m in out[2:])


def test_summarize_trigger_ratio_and_cap() -> None:
    import second_brain.config as sb_config

    with patch.object(sb_config, "env", side_effect=lambda n, d="": ""):
        with patch.object(sb_config, "yaml_get", side_effect=lambda *a, default=None: {
            "context_summarize_ratio": 0.80,
            "context_summarize_max_input_tokens": 0,
        }.get(a[-1], default)):
            assert sb_config.context_summarize_trigger_tokens(200_000) == 160_000
        with patch.object(sb_config, "yaml_get", side_effect=lambda *a, default=None: {
            "context_summarize_ratio": 0.80,
            "context_summarize_max_input_tokens": 64000,
        }.get(a[-1], default)):
            assert sb_config.context_summarize_trigger_tokens(200_000) == 64_000
            assert sb_config.context_summarize_trigger_tokens(50_000) == 40_000


def test_summarize_compacts_to_target() -> None:
    from second_brain import context_compress as cc
    import second_brain.config as sb_config

    msgs: list[dict[str, Any]] = [{"role": "user", "content": "TASK " + ("t" * 3000)}]
    for i in range(40):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": str(i), "type": "function", "function": {"name": "obsidian_get"}}],
            }
        )
        msgs.append({"role": "tool", "content": f"note-{i} " + ("y" * 16000), "tool_call_id": str(i)})
    before = cc._estimate_tokens(msgs)
    assert before > 150_000
    summary_body = "- goal\n- findings\n- paths\n" + ("z" * 200)

    class _SumLLM:
        def invoke(self, _msgs):
            return AIMessage(content=summary_body)

    with patch.object(sb_config, "context_summarize_enabled_default", return_value=True):
        with patch.object(sb_config, "decision_model", return_value="fake"):
            with patch("second_brain.llm.make_chat_openai", return_value=_SumLLM()):
                with patch("second_brain.llm.extract_message_text", return_value=summary_body):
                    out, did = cc.summarize_openai_prefix(msgs, model_limit=200_000, summarize_model="fake")
    assert did is True
    after = cc._estimate_tokens(out)
    assert after <= 22_000
    assert out[0]["content"].startswith("TASK")
    assert "[Context summary]" in str(out[1]["content"])
    assert _openai_tool_pairs_ok(out[2:]) or all(m.get("role") != "tool" for m in out[2:])


def test_tool_budget_defers_fanout_past_cap() -> None:
    from types import SimpleNamespace

    from second_brain.harness import FANOUT_DEFERRED_MSG, ToolBudgetMiddleware

    counter: dict[str, int] = {"n": 0, "doom_loop": 0}
    mw = ToolBudgetMiddleware(max_tool_steps=30, counter=counter, max_parallel_tools=2)
    calls = [{"id": f"c{i}", "name": "obsidian_get", "args": {"path": f"Raw/{i}.md"}} for i in range(4)]
    state = {"messages": [HumanMessage(content="task"), AIMessage(content="", tool_calls=calls)]}
    ran: list[str] = []

    def handler(req: Any) -> ToolMessage:
        ran.append(req.tool_call["id"])
        return ToolMessage(content="ok", tool_call_id=req.tool_call["id"])

    results = [mw.wrap_tool_call(SimpleNamespace(tool_call=c, state=state), handler) for c in calls]
    assert ran == ["c0", "c1"]
    assert results[2].content == FANOUT_DEFERRED_MSG.format(cap=2)
    assert results[3].tool_call_id == "c3"
    assert counter["deferred"] == 2


def test_obsidian_get_pages_long_note() -> None:
    from second_brain.tools import _page_body

    body = "a" * 5000
    head = _page_body("Raw/x.md", body, 0, 2000)
    assert head.startswith("a" * 2000)
    assert 'offset=2000' in head
    tail = _page_body("Raw/x.md", body, 4000, 2000)
    assert tail == "a" * 1000


def test_drop_from_head_keeps_root_task() -> None:
    from types import SimpleNamespace

    from second_brain import context_compress as cc

    msgs: list[dict[str, Any]] = [{"role": "user", "content": "TASK " + ("t" * 2000)}]
    for i in range(6):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": str(i), "type": "function", "function": {"name": "obsidian_get", "arguments": "{}"}}],
            }
        )
        msgs.append({"role": "tool", "content": "y" * 4000, "tool_call_id": str(i)})
    fake = SimpleNamespace(messages=msgs, tokens_before=8000, tokens_after=8000)
    with patch("headroom.compress", return_value=fake):
        out, _before, _after = cc.compress_openai_messages(msgs, model="m", model_limit=10_000, protect_recent=2)
    assert out[0]["content"].startswith("TASK")
    assert len(out) < len(msgs)
    assert out[1].get("role") == "assistant"


def test_summarize_prefix_respects_trigger_override() -> None:
    from second_brain import context_compress as cc
    import second_brain.config as sb_config

    msgs: list[dict[str, Any]] = [{"role": "user", "content": "TASK"}]
    for i in range(8):
        msgs.append({"role": "assistant", "content": f"step {i} " + ("x" * 4000)})
        msgs.append({"role": "user", "content": "go on"})
    with patch.object(sb_config, "context_summarize_enabled_default", return_value=True):
        with patch.object(sb_config, "context_summarize_trigger_tokens", return_value=160_000):
            _out, did = cc.summarize_openai_prefix(msgs, model_limit=200_000, summarize_model="fake")
            assert did is False
            with patch("second_brain.llm.make_chat_openai", return_value=MagicMock()):
                with patch("second_brain.llm.extract_message_text", return_value="- goal\n" + "s" * 100):
                    _out, did = cc.summarize_openai_prefix(
                        msgs, model_limit=200_000, summarize_model="fake", trigger_tokens=5_000
                    )
    assert did is True


def _openai_is_orphan_at(messages: list[dict[str, Any]], idx: int) -> bool:
    if idx >= len(messages):
        return False
    return messages[idx].get("role") == "tool"


if __name__ == "__main__":
    import tempfile

    test_tool_budget_middleware_soft_landing()
    test_tool_budget_keeps_schemas_without_tool_history()
    test_tool_budget_strips_aimessage_name()
    test_offline_skips_double_compress_fallback()
    test_compress_preserves_tool_call_id()
    test_build_tools_includes_new_organs()
    test_delegate_tool_only_when_enabled()
    test_guess_families_only()
    test_resolve_thinking_for_write_and_subagents()
    test_prior_reasoning_injected_in_tool_budget_middleware()
    test_build_continuation_prompt_includes_tail_and_missing()
    test_continue_truncated_on_length_and_missing_headings()
    test_continue_on_missing_headings_when_draft_has_title()
    test_gc_and_compress_never_orphan_tool_messages()
    test_summarize_aligns_cutoff_away_from_tool_midgroup()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        test_session_history_roundtrip(root)
        test_delegate_forensics_rotate_sequence(root)
        test_run_inkling_delegate_deep_search_contract(root)
        test_run_inkling_delegate_allows_max_steps_above_8()
    print("ok")


def test_tool_budget_landing_asks_for_deliverable_not_progress_report() -> None:
    from second_brain.harness import ToolBudgetMiddleware

    counter = {"n": 3}
    mw = ToolBudgetMiddleware(
        max_tool_steps=3,
        counter=counter,
        deliverable="the complete note with sections: ## Задача, ## Вывод",
    )
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["messages"] = list(request.messages or [])
        captured["tool_choice"] = request.tool_choice
        return ModelResponse(result=[AIMessage(content="# Note")])

    req = ModelRequest(
        model=FakeListChatModel(responses=["x"]),
        messages=[HumanMessage(content="write the note")],
        tools=[{"type": "function", "function": {"name": "vault_rag"}}],
    )
    mw.wrap_model_call(req, handler)
    landing = str(captured["messages"][-1].content)
    assert captured["tool_choice"] == "none"
    assert "## Задача" in landing
    assert "summarizing work done" not in landing
    assert "List any remaining tasks" not in landing

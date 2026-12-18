from __future__ import annotations

from second_brain.llm import _is_inkling_model, _thinking_chat_template_kwargs, openai_client_kwargs


def test_thinking_kwargs_qwen_enable_thinking() -> None:
    kw = _thinking_chat_template_kwargs("qwen4-35b-iq2", thinking=True)
    assert kw == {"enable_thinking": True}
    kw_off = _thinking_chat_template_kwargs("qwen4-35b-iq2", thinking=False)
    assert kw_off == {"enable_thinking": False}


def test_thinking_kwargs_inkling_reasoning_effort() -> None:
    kw = _thinking_chat_template_kwargs("inkling-2-mini", thinking=True)
    assert kw == {"reasoning_effort": "medium"}
    kw_off = _thinking_chat_template_kwargs("inkling-2-mini", thinking=False)
    assert kw_off == {"reasoning_effort": "none"}


def test_is_inkling_model() -> None:
    assert _is_inkling_model("inkling-2-mini")
    assert _is_inkling_model("G:\\hf\\Inkling-2-Mini.gguf")
    assert not _is_inkling_model("qwen4-35b-iq2")


def test_openai_client_kwargs_branches_by_model(monkeypatch) -> None:
    monkeypatch.setenv("HEADROOM_OFFLINE", "1")
    q = openai_client_kwargs(model="qwen4-35b-iq2", thinking=True, base_url="http://127.0.0.1:9/v1", api_key="x")
    assert q["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    i = openai_client_kwargs(model="inkling-2-mini", thinking=True, base_url="http://127.0.0.1:9/v1", api_key="x")
    assert i["extra_body"]["chat_template_kwargs"] == {"reasoning_effort": "medium"}


def test_reasoning_levels_map_per_model() -> None:
    from second_brain.llm import reasoning_chat_template_kwargs

    assert reasoning_chat_template_kwargs("inkling-2-mini", "high") == {"reasoning_effort": "high"}
    assert reasoning_chat_template_kwargs("inkling-2-mini", "off") == {"reasoning_effort": "none"}
    assert reasoning_chat_template_kwargs("qwen4-35b-iq2", "low") == {"enable_thinking": True}
    assert reasoning_chat_template_kwargs("qwen4-35b-iq2", "off") == {"enable_thinking": False}


def test_reasoning_middleware_overrides_extra_body() -> None:
    from second_brain.harness import ReasoningMiddleware

    seen: dict = {}

    class Req:
        model_settings = {"temperature": 0.1}

        def override(self, **kw):
            seen.update(kw)
            return self

    state: dict[str, str] = {}
    mw = ReasoningMiddleware(model="inkling-2-mini", state=state)
    mw.wrap_model_call(Req(), lambda r: r)
    assert not seen
    state["level"] = "high"
    mw.wrap_model_call(Req(), lambda r: r)
    assert seen["model_settings"]["extra_body"] == {"chat_template_kwargs": {"reasoning_effort": "high"}}
    assert seen["model_settings"]["temperature"] == 0.1


def test_set_reasoning_tool_updates_state() -> None:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    state: dict[str, str] = {}
    tools = build_tools(SequentialThinkingSession(), include={"set_reasoning"}, reasoning_state=state)
    tool = next(t for t in tools if t.name == "set_reasoning")
    assert tool.invoke({"level": "low"}) == "reasoning=low"
    assert state == {"level": "low"}
    assert tool.invoke({"level": "bogus"}).startswith("TOOL_ERROR")
    assert state == {"level": "low"}

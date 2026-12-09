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

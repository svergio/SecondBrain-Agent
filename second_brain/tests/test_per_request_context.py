from __future__ import annotations

import threading
from typing import Any

from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from second_brain.long_read import FOLD_PREFIX

SLOT_TOKENS = 68_266


def _text(tag: str, n: int) -> str:
    line = f"{tag}: kafka retention and consumer lag notes for the homelab cluster\n"
    return (line * (n // len(line) + 1))[:n]


def _tool_history_40k() -> list[Any]:
    msgs: list[Any] = [HumanMessage(content="summarize the cluster notes")]
    for i in range(1, 6):
        msgs.append(
            AIMessage(
                content="",
                tool_calls=[{"name": "obsidian_get", "args": {"path": f"n{i}.md"}, "id": f"t{i}"}],
            )
        )
        msgs.append(ToolMessage(content=_text(f"doc{i}", 20_000), tool_call_id=f"t{i}", name="obsidian_get"))
    msgs.append(AIMessage(content="reading"))
    return msgs


def _msg_chars(messages: list[Any]) -> int:
    return sum(len(str(getattr(m, "content", "") or "")) for m in messages)


def test_configured_slot_limit_folds_40k_tool_history_within_budget(monkeypatch) -> None:
    from second_brain import chat_slots as cs
    from second_brain import config
    from second_brain.context_compress import (
        HeadroomCompressMiddleware,
        compute_dynamic_output_limit,
        headroom_model_limit,
    )

    monkeypatch.setenv("SECOND_BRAIN_HEADROOM_MODEL_LIMIT", str(SLOT_TOKENS))
    config.invalidate_yaml_cache()
    limit = headroom_model_limit()
    assert limit == SLOT_TOKENS

    msgs = _tool_history_40k()
    before = cs.estimate_prompt_tokens(_msg_chars(msgs))
    assert 35_000 <= before <= 45_000

    cs.set_chat_slots_for_tests(3)
    other_in = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with cs.chat_slot(input_chars=50_000, max_tokens=40_000):
            other_in.set()
            release.wait(timeout=3)

    t = threading.Thread(target=holder)
    captured: dict[str, Any] = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["messages"] = list(request.messages or [])
        captured["settings"] = dict(request.model_settings or {})
        return ModelResponse(result=[AIMessage(content="ok")])

    try:
        t.start()
        assert other_in.wait(timeout=2)
        with cs.chat_slot(input_chars=_msg_chars(msgs), max_tokens=8_192):
            avail = cs.available_context_tokens(limit)
            assert avail == limit
            mw = HeadroomCompressMiddleware(protect_recent=4, enabled=True, min_messages=4)
            req = ModelRequest(
                model=FakeListChatModel(responses=["ok"]),
                messages=list(msgs),
                tools=[],
                model_settings={"max_tokens": 65_536},
            )
            mw.wrap_model_call(req, handler)
            after_msgs = captured["messages"]
            after = cs.estimate_prompt_tokens(_msg_chars(after_msgs))
            folded = any(
                isinstance(m, ToolMessage) and str(m.content or "").startswith(FOLD_PREFIX)
                for m in after_msgs
            )
            summarized = any("[Context summary]" in str(getattr(m, "content", "") or "") for m in after_msgs)
            dyn = compute_dynamic_output_limit(
                65_536,
                input_tokens=after,
                context_limit=avail,
            )
            assert folded or summarized
            assert after + dyn <= SLOT_TOKENS
    finally:
        release.set()
        t.join(timeout=2)
        cs.set_chat_slots_for_tests(None)


def test_hybrid_launcher_cwd_loads_slot_context_limit(monkeypatch) -> None:
    from second_brain import config

    monkeypatch.delenv("SECOND_BRAIN_HEADROOM_MODEL_LIMIT", raising=False)
    monkeypatch.delenv("SECOND_BRAIN_CONFIG", raising=False)
    monkeypatch.chdir(config.REPO_ROOT)
    config.invalidate_yaml_cache()
    try:
        loaded = config.config_path()
        assert loaded.is_file()
        packaged = {
            (config.REPO_ROOT / "config" / "second_brain.yaml").resolve(),
            (config.PACKAGE_ROOT / "config" / "second_brain.yaml").resolve(),
        }
        assert loaded in packaged
        yaml_limit = config.yaml_get("harness", "headroom_model_limit", default=None)
        assert yaml_limit is not None
        assert config.headroom_model_limit_default() == max(8_000, int(yaml_limit))
    finally:
        config.invalidate_yaml_cache()


def test_available_context_tokens_ignores_other_slots(monkeypatch) -> None:
    from second_brain import chat_slots as cs

    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "200000")
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", "180000")
    cs.set_chat_slots_for_tests(3)
    slot1_in = threading.Event()
    release = threading.Event()
    observed: dict[str, int] = {}

    def holder() -> None:
        with cs.chat_slot(input_chars=50_000, max_tokens=40_000):
            slot1_in.set()
            release.wait(timeout=3)

    t = threading.Thread(target=holder)
    try:
        t.start()
        assert slot1_in.wait(timeout=2)
        with cs.chat_slot(input_chars=15_000, max_tokens=16_384):
            observed["avail"] = cs.available_context_tokens(SLOT_TOKENS)
        release.set()
        t.join(timeout=2)
        assert observed["avail"] == SLOT_TOKENS
    finally:
        release.set()
        cs.set_chat_slots_for_tests(None)

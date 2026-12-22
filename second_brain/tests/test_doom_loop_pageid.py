from __future__ import annotations

import os
from typing import Any

from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

os.environ.setdefault("HEADROOM_OFFLINE", "1")
os.environ.setdefault("SECOND_BRAIN_HEADROOM", "1")

VARIANTS = [
    "Wiki/Technologies/vLLM.md",
    "/Wiki/Technologies/vLLM",
    "[[Wiki/Technologies/vLLM|vLLM]]",
    "wiki/technologies/VLLM",
]


def _sig(name: str, args: dict[str, Any]) -> str:
    from second_brain.harness import canonical_call_signature

    return canonical_call_signature(name, args)


def _middleware() -> tuple[Any, dict[str, int]]:
    from second_brain.harness import ToolBudgetMiddleware

    counter = {"n": 0}
    return ToolBudgetMiddleware(max_tool_steps=50, counter=counter), counter


def _run_wrap(mw: Any, calls: list[tuple[str, dict[str, Any]]]) -> None:
    msgs: list[Any] = [HumanMessage(content="read vllm")]
    for i, (name, args) in enumerate(calls):
        msgs.append(AIMessage(content="", tool_calls=[{"id": f"c{i}", "name": name, "args": args}]))
        msgs.append(ToolMessage(content="page body", tool_call_id=f"c{i}"))

    def handler(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(content="ok")])

    mw.wrap_model_call(
        ModelRequest(model=FakeListChatModel(responses=["ok"]), messages=msgs, tools=[]),
        handler,
    )


def test_spelling_variants_collapse_to_one_signature() -> None:
    for tool in ("obsidian_get", "vault_links"):
        assert len({_sig(tool, {"path": p}) for p in VARIANTS}) == 1


def test_more_spellings_collapse() -> None:
    base = _sig("obsidian_get", {"path": "Wiki/Technologies/vLLM"})
    for p in (
        "  Wiki\\Technologies\\vLLM.md  ",
        "Wiki/Technologies/vLLM#Install",
        "[[Wiki/Technologies/vLLM#Install|how to]]",
        "Wiki/Technologies/vLLM.MD/",
    ):
        assert _sig("obsidian_get", {"path": p}) == base


def test_different_pages_differ() -> None:
    assert _sig("obsidian_get", {"path": "Wiki/Technologies/vLLM"}) != _sig(
        "obsidian_get", {"path": "Wiki/Technologies/Ollama"}
    )


def test_different_tools_on_same_page_differ() -> None:
    assert _sig("obsidian_get", {"path": "Wiki/X"}) != _sig("vault_links", {"path": "Wiki/X"})


def test_non_path_args_keep_calls_distinct() -> None:
    a = _sig("vault_grep", {"pattern": "kv cache", "path": "Wiki/Technologies/vLLM.md"})
    b = _sig("vault_grep", {"pattern": "paged attention", "path": "/Wiki/Technologies/vLLM"})
    c = _sig("vault_grep", {"pattern": "kv cache", "path": "[[Wiki/Technologies/vLLM]]"})
    assert a != b
    assert a == c


def test_other_tools_keep_raw_args_behavior() -> None:
    assert _sig("vault_rag", {"query": "vllm"}) != _sig("vault_rag", {"query": "ollama"})
    assert _sig("vault_grep", {"pattern": "vllm"}) != _sig("vault_grep", {"pattern": "VLLM"})
    assert _sig("write_file", {"path": "A.md", "content": "x"}) != _sig(
        "write_file", {"path": "a", "content": "x"}
    )
    assert _sig("obsidian_list", {"path": "Wiki"}) != _sig("obsidian_list", {"path": "wiki/"})


def test_empty_or_missing_path_falls_back_to_raw_args() -> None:
    assert _sig("vault_grep", {"pattern": "a", "path": ""}) != _sig("vault_grep", {"pattern": "b", "path": ""})
    assert _sig("obsidian_get", {"path": "[[|]]"}) == _sig("obsidian_get", {"path": "[[|]]"})
    assert _sig("obsidian_get", {}) == _sig("obsidian_get", None)


def test_three_variant_repeats_trip_doom_loop_on_recording_path() -> None:
    mw, counter = _middleware()
    assert mw.note_tool_call("obsidian_get", {"path": VARIANTS[0]}) is False
    assert mw.note_tool_call("obsidian_get", {"path": VARIANTS[1]}) is False
    assert mw.note_tool_call("obsidian_get", {"path": VARIANTS[2]}) is True
    assert counter["doom_loop"] == 1


def test_three_variant_repeats_trip_doom_loop_via_message_rebuild() -> None:
    mw, counter = _middleware()
    _run_wrap(mw, [("obsidian_get", {"path": p}) for p in VARIANTS[:3]])
    assert counter.get("doom_loop") == 1


def test_distinct_pages_do_not_trip_doom_loop() -> None:
    mw, counter = _middleware()
    for page in ("Wiki/A", "Wiki/B", "Wiki/C"):
        assert mw.note_tool_call("obsidian_get", {"path": page}) is False
    assert "doom_loop" not in counter

    mw2, counter2 = _middleware()
    _run_wrap(mw2, [("obsidian_get", {"path": page}) for page in ("Wiki/A", "Wiki/B", "Wiki/C")])
    assert "doom_loop" not in counter2


def test_abab_with_variants_trips_doom_loop() -> None:
    a = ["Wiki/Technologies/vLLM.md", "[[Wiki/Technologies/vLLM|vLLM]]"]
    b = ["Wiki/Technologies/Ollama", "/wiki/technologies/ollama.md"]

    mw, counter = _middleware()
    results = [
        mw.note_tool_call("obsidian_get", {"path": a[0]}),
        mw.note_tool_call("obsidian_get", {"path": b[0]}),
        mw.note_tool_call("obsidian_get", {"path": a[1]}),
        mw.note_tool_call("obsidian_get", {"path": b[1]}),
    ]
    assert results == [False, False, False, True]
    assert counter["doom_loop"] == 1

    mw2, counter2 = _middleware()
    _run_wrap(
        mw2,
        [
            ("obsidian_get", {"path": a[0]}),
            ("obsidian_get", {"path": b[0]}),
            ("obsidian_get", {"path": a[1]}),
            ("obsidian_get", {"path": b[1]}),
        ],
    )
    assert counter2.get("doom_loop") == 1


def test_vault_rag_query_spacing_and_case_collapse() -> None:
    assert _sig("vault_rag", {"query": "Sber  Queue", "k": 5}) == _sig("vault_rag", {"query": "sber queue", "k": 5})


def test_non_adjacent_repeats_trip_doom_loop() -> None:
    mw, counter = _middleware()
    calls = [
        ("vault_rag", {"query": "s1", "k": 5}),
        ("vault_rag", {"query": "s2", "k": 5}),
        ("vault_rag", {"query": "s3", "k": 5}),
        ("vault_rag", {"query": "s2", "k": 5}),
    ]
    assert [mw.note_tool_call(n, a) for n, a in calls] == [False, False, False, False]
    assert mw.note_tool_call("vault_rag", {"query": "S1", "k": 5}) is True
    assert counter["doom_loop"] == 1


def test_stateful_tool_repeats_do_not_trip() -> None:
    mw, counter = _middleware()
    for _ in range(2):
        assert mw.note_tool_call("todoread", {}) is False
        assert mw.note_tool_call("vault_rag", {"query": "x"}) is False
        assert mw.note_tool_call("set_reasoning", {"level": "low"}) is False
    assert "doom_loop" not in counter


def test_replayed_session_history_does_not_trip() -> None:
    mw, counter = _middleware()
    msgs: list[Any] = [HumanMessage(content="old cycle")]
    for i in range(3):
        msgs.append(AIMessage(content="", tool_calls=[{"id": f"o{i}", "name": "vault_rag", "args": {"query": "same"}}]))
        msgs.append(ToolMessage(content="hits", tool_call_id=f"o{i}"))
    msgs.append(AIMessage(content="done"))
    msgs.append(HumanMessage(content="new cycle"))
    msgs.append(AIMessage(content="", tool_calls=[{"id": "n0", "name": "vault_rag", "args": {"query": "same"}}]))
    msgs.append(ToolMessage(content="hits", tool_call_id="n0"))

    def handler(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(content="ok")])

    mw.wrap_model_call(ModelRequest(model=FakeListChatModel(responses=["ok"]), messages=msgs, tools=[]), handler)
    assert "doom_loop" not in counter

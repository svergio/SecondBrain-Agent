from __future__ import annotations

import os
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

os.environ.setdefault("HEADROOM_OFFLINE", "1")
os.environ.setdefault("SECOND_BRAIN_HEADROOM", "1")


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
    assert after < before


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

    test_compress_preserves_tool_call_id()
    test_build_tools_includes_new_organs()
    test_delegate_tool_only_when_enabled()
    test_guess_families_only()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        test_session_history_roundtrip(root)
        test_delegate_forensics_rotate_sequence(root)
    print("ok")

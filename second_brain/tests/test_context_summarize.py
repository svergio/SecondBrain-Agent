from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from second_brain.context_compress import (
    CONTEXT_SUMMARY_MARKER,
    _estimate_tokens,
    summarize_openai_prefix,
)


def _fat_history(n: int = 12) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [{"role": "system", "content": "sys"}]
    for i in range(n):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {"name": "vault_rag", "arguments": "{}"},
                    }
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": ("FINDING " + str(i) + " ") * 200})
    msgs.append({"role": "user", "content": "continue"})
    return msgs


def test_summarize_skips_when_under_ratio(monkeypatch) -> None:
    monkeypatch.setenv("SECOND_BRAIN_CONTEXT_SUMMARIZE", "1")
    msgs = [{"role": "user", "content": "short"}]
    out, did = summarize_openai_prefix(msgs, model_limit=200_000, force=False)
    assert did is False
    assert out == msgs


def test_summarize_replaces_prefix_with_marker(monkeypatch) -> None:
    monkeypatch.setenv("SECOND_BRAIN_CONTEXT_SUMMARIZE", "1")
    msgs = _fat_history(10)
    assert _estimate_tokens(msgs) > 1000

    fake_resp = MagicMock()
    fake_resp.content = (
        "- Goal: curate Raw\n"
        "- Found Homelab/_HOME.md\n"
        "- Error: none\n"
        "- TODO: write note"
    )

    class _FakeLLM:
        def invoke(self, _msgs):
            return fake_resp

    with patch("second_brain.llm.make_chat_openai", return_value=_FakeLLM()):
        with patch(
            "second_brain.llm.extract_message_text",
            return_value=fake_resp.content,
        ):
            out, did = summarize_openai_prefix(
                msgs,
                protect_recent=4,
                model_limit=2_000,
                summarize_model="qwen4-35b-iq2",
                force=True,
            )
    assert did is True
    assert out[0]["role"] == "user"
    assert CONTEXT_SUMMARY_MARKER in out[0]["content"]
    assert "Homelab/_HOME.md" in out[0]["content"]
    # recent tail preserved
    assert out[-1]["content"] == "continue"
    assert len(out) < len(msgs)


def test_summarize_failure_keeps_original(monkeypatch) -> None:
    monkeypatch.setenv("SECOND_BRAIN_CONTEXT_SUMMARIZE", "1")
    msgs = _fat_history(8)

    def boom(*_a, **_k):
        raise RuntimeError("no llm")

    with patch("second_brain.llm.make_chat_openai", side_effect=boom):
        out, did = summarize_openai_prefix(
            msgs,
            protect_recent=4,
            model_limit=2_000,
            force=True,
        )
    assert did is False
    assert out == msgs

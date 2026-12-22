from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from second_brain import config, llm, long_read
from second_brain.long_read import FOLD_PREFIX, fold_tool_messages, recall, scan_docs


def _text(tag: str, n: int) -> str:
    line = f"{tag}: kafka retention and consumer lag notes for the homelab cluster\n"
    return (line * (n // len(line) + 1))[:n]


def _call(i: int) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "obsidian_get", "args": {"path": f"n{i}.md"}, "id": f"t{i}"}])


def _tool(i: int, text: str) -> ToolMessage:
    return ToolMessage(content=text, tool_call_id=f"t{i}", name="obsidian_get")


def _handle(stub: str) -> str:
    m = re.match(re.escape(FOLD_PREFIX) + r"#(\w+)", stub)
    assert m, stub
    return m.group(1)


def _history(sizes: list[int]) -> list[Any]:
    msgs: list[Any] = [HumanMessage(content="summarize the cluster notes")]
    for i, n in enumerate(sizes, 1):
        msgs += [_call(i), _tool(i, _text(f"doc{i}", n))]
    return msgs + [AIMessage(content="reading")]


def test_fold_below_trigger_changes_nothing() -> None:
    msgs = _history([5000, 2000, 1500])
    out = fold_tool_messages(msgs, model_limit=100_000, protect_recent=2)
    assert [m.content for m in out] == [m.content for m in msgs]


def test_fold_stubs_oldest_large_outputs_until_target() -> None:
    msgs = _history([5000, 2000, 1500])
    out = fold_tool_messages(msgs, model_limit=6000, protect_recent=2)

    first, second, recent = out[2], out[4], out[6]
    assert first.content.startswith(FOLD_PREFIX)
    assert "tool=obsidian_get" in first.content and "chars=5000" in first.content
    assert first.tool_call_id == "t1"
    assert first.content.startswith(FOLD_PREFIX) or not second.content.startswith(FOLD_PREFIX)
    assert recent.content == msgs[6].content
    assert recall(_handle(first.content), max_chars=10_000) == msgs[2].content


def test_fold_never_touches_protected_recent_or_small_outputs() -> None:
    msgs = _history([800, 3000, 3000, 3000])
    out = fold_tool_messages(msgs, model_limit=2000, protect_recent=2)

    assert out[2].content == msgs[2].content
    assert out[4].content.startswith(FOLD_PREFIX) and out[6].content.startswith(FOLD_PREFIX)
    assert out[8].content == msgs[8].content
    assert [getattr(m, "tool_call_id", None) for m in out] == [getattr(m, "tool_call_id", None) for m in msgs]


def test_recall_pages_exact_text() -> None:
    msgs = _history([15_000, 100])
    stub = fold_tool_messages(msgs, model_limit=4000, protect_recent=2)[2].content
    handle = _handle(stub)
    original = msgs[2].content

    page = recall(handle, max_chars=1000)
    assert page.startswith(original[:1000])
    assert "offset=1000" in page
    assert recall(f"#{handle}", offset=1000, max_chars=20_000) == original[1000:]


def test_recall_unknown_handle_is_explained() -> None:
    out = recall("deadbeef00")
    assert "unknown handle" in out


FACT = "Kafka retention on the homelab broker is 7 days with compaction for the offsets topic."


@pytest.fixture()
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    monkeypatch.delenv("SECOND_BRAIN_READER_MODEL", raising=False)
    return tmp_path


def _write(vault: Path, rel: str, text: str) -> None:
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class FakeReader:
    def __init__(self, fail_on: str = "") -> None:
        self.fail_on = fail_on
        self.models: list[str] = []
        self.chunks: list[str] = []
        self.lock = threading.Lock()

    def make(self, model: str, **_: Any) -> Any:
        reader = self

        class Chat:
            def invoke(self, messages: list[Any]) -> str:
                chunk = messages[-1].content.split("CHUNK:\n", 1)[1]
                with reader.lock:
                    reader.models.append(model)
                    reader.chunks.append(chunk)
                if reader.fail_on and reader.fail_on in chunk:
                    raise TimeoutError("reader timed out")
                if "Kafka retention" not in chunk:
                    return '{"relevant": false, "evidence": []}'
                return "Sure:\n" + json.dumps(
                    {
                        "relevant": True,
                        "evidence": [
                            {"quote": "Kafka retention on the homelab broker is 7 days", "note": "retention"},
                            {"quote": "Kafka retention on the homelab broker is 30 days", "note": "invented"},
                        ],
                    }
                )

        return Chat()


@pytest.fixture()
def reader(monkeypatch: pytest.MonkeyPatch) -> FakeReader:
    fake = FakeReader()
    monkeypatch.setattr(llm, "make_chat_openai", fake.make)
    monkeypatch.setattr(llm, "extract_message_text", lambda resp, **_: resp)
    return fake


def test_scan_docs_keeps_only_verbatim_quotes_with_location(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/kafka.md", "# Kafka\n\n" + "filler line about storage\n" * 20 + FACT + "\n")

    out = scan_docs("what is the kafka retention?", "Homelab/kafka.md", parent_model="qwen-test")

    assert '[Homelab/kafka.md@0] "Kafka retention on the homelab broker is 7 days"' in out
    assert "30 days" not in out
    assert set(reader.models) == {"qwen-test"}


def test_scan_docs_skips_protected_and_machine_paths(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Важно/secret.md", FACT)
    _write(vault, "Raw/_machine/state.md", FACT)

    out = scan_docs("kafka retention?", "Важно/secret.md, Raw/_machine/state.md")

    assert reader.chunks == []
    assert "missing" in out and "Важно/secret.md" in out and "Raw/_machine/state.md" in out


def test_scan_docs_glob_expands_to_vault_files(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/a.md", "nothing relevant here")
    _write(vault, "Homelab/b.md", FACT)
    _write(vault, "Life/c.md", FACT)

    out = scan_docs("kafka retention?", "/Homelab/*.md")

    assert "chunks=2" in out
    assert "[Homelab/b.md@0]" in out
    assert "Life/c.md" not in out


def test_scan_docs_doc_of_exactly_one_chunk_is_read_once(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/kafka.md", ("x" * 3900 + FACT)[-4000:])

    out = scan_docs("kafka retention?", "Homelab/kafka.md", chunk_chars=4000)

    assert "chunks=1" in out
    assert out.count('"Kafka retention on the homelab broker is 7 days"') == 1


def test_scan_docs_reads_tail_past_first_chunk(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/long.md", "x" * 9000 + "\n" + FACT + "\n")

    out = scan_docs("kafka retention?", "Homelab/long.md", chunk_chars=4000)

    assert "chunks=3" in out
    assert "@7200]" in out


def test_scan_docs_reports_chunk_cap(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/huge.md", "y" * (3600 * (long_read.MAX_CHUNKS + 5)))

    out = scan_docs("kafka retention?", "Homelab/huge.md", chunk_chars=4000)

    assert f"chunks={long_read.MAX_CHUNKS}" in out
    assert "5 chunks over the" in out
    assert len(reader.chunks) == long_read.MAX_CHUNKS


def test_scan_docs_requires_question(vault: Path, reader: FakeReader) -> None:
    assert scan_docs("  ", "Homelab/kafka.md").startswith("scan_docs: question is required")
    assert reader.chunks == []


def test_scan_docs_reports_reader_errors(vault: Path, reader: FakeReader) -> None:
    reader.fail_on = "broken"
    _write(vault, "Homelab/ok.md", FACT)
    _write(vault, "Homelab/bad.md", "broken doc")

    out = scan_docs("kafka retention?", "Homelab/ok.md\nHomelab/bad.md")

    assert "[Homelab/ok.md@0]" in out
    assert "reader errors: Homelab/bad.md@0: TimeoutError" in out


def test_scan_docs_bad_source_does_not_hide_good_ones(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Homelab/ok.md", FACT)

    out = scan_docs("kafka retention?", "../outside.md, Homelab/ok.md")

    assert "[Homelab/ok.md@0]" in out
    assert "missing sources: ../outside.md" in out


def test_scan_docs_glob_skips_machine_before_file_cap(vault: Path, reader: FakeReader) -> None:
    for i in range(45):
        _write(vault, f"Raw/_machine/revisions/rev_{i:02d}.md", "rev")
    _write(vault, "Raw/docs/guide.md", FACT)

    out = scan_docs("kafka retention?", "Raw/**/*.md")

    assert "[Raw/docs/guide.md@0]" in out
    assert "nothing to read" not in out


def test_scan_docs_directory_reads_text_files(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Raw/docs/guide.md", FACT)

    out = scan_docs("kafka retention?", "Raw/docs")

    assert "[Raw/docs/guide.md@0]" in out


def test_scan_docs_skips_empty_file_without_reader_call(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Raw/docs/empty.md", "")

    out = scan_docs("kafka retention?", "Raw/docs/empty.md")

    assert reader.chunks == []
    assert "nothing to read" in out


def test_scan_docs_skips_pdf_binary(vault: Path, reader: FakeReader) -> None:
    path = vault / "Raw" / "book.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.7\n" + b"\x89\xfe\x00\xffstream" * 5000)

    out = scan_docs("chapter 1?", "Raw/book.pdf", chunk_chars=4000)

    assert reader.chunks == []
    assert "nothing to read" in out


def test_scan_docs_overlap_does_not_repeat_the_same_quote(vault: Path, reader: FakeReader) -> None:
    _write(vault, "Raw/docs/overlap.md", "a" * 3700 + " " + FACT + " " + "b" * 3700)

    out = scan_docs("kafka retention?", "Raw/docs/overlap.md", chunk_chars=4000)

    assert out.count('"Kafka retention on the homelab broker is 7 days"') == 1


def test_scan_docs_reports_glob_file_cap(vault: Path, reader: FakeReader) -> None:
    for i in range(long_read.MAX_GLOB_FILES + 5):
        _write(vault, f"Homelab/n{i:02d}.md", FACT if i == 0 else "nothing relevant here")

    out = scan_docs("kafka retention?", "Homelab/*.md")

    assert "5 files over the" in out
    assert len(reader.chunks) == long_read.MAX_GLOB_FILES


def _tool_names(include: set[str] | None) -> set[str]:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    return {getattr(t, "name", "") for t in build_tools(SequentialThinkingSession(), include=include)}


def test_reading_agents_get_recall_and_scan_docs() -> None:
    assert _tool_names({"obsidian_get"}) == {"obsidian_get", "recall", "scan_docs"}


def test_non_reading_agents_get_recall_only() -> None:
    assert _tool_names({"calendar_now"}) == {"calendar_now", "recall"}


def test_no_include_keeps_every_tool() -> None:
    names = _tool_names(None)
    assert {"recall", "scan_docs", "obsidian_get", "calendar_now", "vault_grep"} <= names

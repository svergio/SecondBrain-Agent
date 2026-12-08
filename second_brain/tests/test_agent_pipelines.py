from __future__ import annotations

from pathlib import Path
from typing import Any


def test_mid_batch_delegate_allows_queued_jobs(tmp_path: Path) -> None:
    from second_brain.model_broker import ModelBroker

    vault = Path(tmp_path)
    (vault / "Raw" / "_machine").mkdir(parents=True)
    broker = ModelBroker(vault, persist=True)
    broker._state["active_model"] = "qwen4-35b-iq2"
    broker.enqueue("qwen4-35b-iq2", "synthesize-note", {"dest_rel": "Homelab/A.md"})
    broker.enqueue("qwen4-35b-iq2", "synthesize-note", {"dest_rel": "Homelab/B.md"})
    assert broker.queue_size("qwen4-35b-iq2") == 2

    try:
        broker.rotate_to("inkling-2-mini")
        raise AssertionError("expected Refuse rotate with queued jobs")
    except RuntimeError as exc:
        assert "still queued" in str(exc)

    # Mid-batch delegate must not refuse (swap itself may fail offline — only queue gate matters)
    try:
        broker.rotate_to("inkling-2-mini", allow_mid_batch=True)
    except RuntimeError as exc:
        msg = str(exc).lower()
        assert "still queued" not in msg
        # MainW unreachable / model not in list is OK offline
        assert "queued" not in msg or "refuse rotate" not in msg


def test_decide_curation_plan_calls_agent_loop(tmp_path: Path) -> None:
    from second_brain.pipelines import curation as cur

    calls: list[dict[str, Any]] = []

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"task": task[:80], **{k: kwargs.get(k) for k in (
            "agent_name", "session_id", "include_tools", "max_steps", "enable_delegate"
        )}})
        return {
            "ok": True,
            "answer": '{"delete":[],"groups":[],"singles":[{"title":"T","family":"Homelab","rel":"Raw/a.md","tags":[],"reason":"x"}]}',
        }

    orig = cur.run_agent_loop
    cur.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        plan = cur.decide_curation_plan(
            Path(tmp_path),
            [
                {
                    "rel": "Raw/a.md",
                    "chars": 100,
                    "turns_count": 2,
                    "is_smoke_hint": False,
                    "title": "a",
                    "user_preview": "hi",
                    "assistant_preview": "yo",
                }
            ],
            decision_model="qwen4-35b-iq2",
        )
    finally:
        cur.run_agent_loop = orig  # type: ignore[assignment]

    assert calls
    assert calls[0]["agent_name"] == "curate-decide"
    assert str(calls[0]["session_id"]).startswith("curate-decide-")
    tools = calls[0]["include_tools"] or set()
    assert "vault_rag" in tools
    assert "web_search" in tools
    assert "fetch_url" in tools
    assert int(calls[0]["max_steps"] or 0) == 6
    assert plan["singles"][0]["family"] == "Homelab"


def test_draft_wiki_page_calls_agent_loop() -> None:
    from second_brain.pipelines import wiki as w

    calls: list[dict[str, Any]] = []

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"agent_name": kwargs.get("agent_name"), "session_id": kwargs.get("session_id"),
                      "include_tools": kwargs.get("include_tools")})
        return {
            "ok": True,
            "answer": "# Redis\n\n## Определение\nx\n## Зачем важно\ny\n## Как устроено\nz\n## Связи\n-\n## Источники\n### Vault\n-\n### Web\n-",
        }

    orig = w.run_agent_loop
    w.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        md = w.draft_wiki_page(
            {"name": "Redis", "kind": "term", "aliases": [], "source_paths": ["Homelab/x.md"]},
            "qwen4-35b-iq2",
            800,
            web="- redis.io",
            vault_ctx="VAULT: empty",
        )
    finally:
        w.run_agent_loop = orig  # type: ignore[assignment]

    assert calls
    assert calls[0]["agent_name"] == "wiki-write"
    assert str(calls[0]["session_id"]).startswith("wiki-write-")
    assert "web_search" in (calls[0]["include_tools"] or set())
    assert "# Redis" in md or "title: Redis" in md


def test_draft_thought_llm_calls_agent_loop(tmp_path: Path) -> None:
    from second_brain.pipelines import thought as th

    vault = Path(tmp_path)
    (vault / "Raw").mkdir(parents=True, exist_ok=True)
    src = vault / "Raw" / "note.md"
    src.write_text("# chat\nuser: hi\n", encoding="utf-8")

    calls: list[dict[str, Any]] = []

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"agent_name": kwargs.get("agent_name"), "session_id": kwargs.get("session_id"),
                      "include_tools": kwargs.get("include_tools")})
        return {
            "ok": True,
            "answer": "# Тема\n\n## Задача\na\n## Вывод\nb\n## Разбор\nc\n## Ход\nd\n## Источники\n### Заметки\n-\n### Web\n-",
        }

    orig = th.run_agent_loop
    th.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        md = th.draft_thought_llm(
            vault,
            {
                "family": "Homelab",
                "source_rel": "Raw/note.md",
                "target_path": "Homelab/Тема.md",
                "related": [],
                "urls": [],
                "turns": [],
                "code_blocks": [],
            },
            model="qwen4-35b-iq2",
            max_tokens=900,
        )
    finally:
        th.run_agent_loop = orig  # type: ignore[assignment]

    assert calls
    assert calls[0]["agent_name"] == "thought-write"
    assert "homelab" in str(calls[0]["session_id"])
    assert "vault_grep" in (calls[0]["include_tools"] or set())
    assert "## Задача" in md


def test_synthesize_passes_broker_and_tools(tmp_path: Path) -> None:
    from second_brain.pipelines import curation as cur

    vault = Path(tmp_path)
    (vault / "Raw").mkdir(parents=True, exist_ok=True)
    (vault / "Homelab").mkdir(parents=True, exist_ok=True)
    rel = "Raw/src.md"
    (vault / rel).write_text("user: hello\nassistant: world https://example.com\n", encoding="utf-8")

    calls: list[dict[str, Any]] = []

    class FakeBroker:
        pass

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(
            {
                "agent_name": kwargs.get("agent_name"),
                "enable_delegate": kwargs.get("enable_delegate"),
                "broker": kwargs.get("broker"),
                "include_tools": kwargs.get("include_tools"),
                "session_id": kwargs.get("session_id"),
            }
        )
        return {
            "ok": True,
            "answer": (
                "---\ntitle: Test\n---\n# Test\n\n> [!abstract]\n> x\n\n"
                "## Задача\na\n## Вывод\nb\n## Разбор\nc\n## Ход\nd\n"
                "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
            ),
        }

    # Avoid real Obsidian REST / verify failures: stub put + verify soft path
    orig_loop = cur.run_agent_loop
    orig_put = cur.tool_obsidian_put
    orig_verify = cur.verify_thought_markdown
    cur.run_agent_loop = fake_loop  # type: ignore[assignment]
    cur.tool_obsidian_put = lambda path, content: f"wrote http=204 path={path}"  # type: ignore[assignment]
    cur.verify_thought_markdown = lambda *a, **k: []  # type: ignore[assignment]
    try:
        res = cur.synthesize_curated_note(
            vault,
            {
                "title": "Test",
                "family": "Homelab",
                "dest_rel": "Homelab/Test.md",
                "rels": [rel],
                "related": [],
                "required_links": [],
                "tags": [],
                "recommended_max_tokens": 1200,
            },
            writer_model="qwen4-35b-iq2",
            broker=FakeBroker(),  # type: ignore[arg-type]
        )
    finally:
        cur.run_agent_loop = orig_loop  # type: ignore[assignment]
        cur.tool_obsidian_put = orig_put  # type: ignore[assignment]
        cur.verify_thought_markdown = orig_verify  # type: ignore[assignment]

    assert calls
    assert calls[0]["agent_name"] == "curate-write"
    assert calls[0]["enable_delegate"] is True
    assert calls[0]["broker"] is not None
    assert "delegate_to_inkling" in (calls[0]["include_tools"] or set())
    assert res.get("ok") is True


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        test_mid_batch_delegate_allows_queued_jobs(Path(td))
    with tempfile.TemporaryDirectory() as td:
        test_decide_curation_plan_calls_agent_loop(Path(td))
    test_draft_wiki_page_calls_agent_loop()
    with tempfile.TemporaryDirectory() as td:
        test_draft_thought_llm_calls_agent_loop(Path(td))
    with tempfile.TemporaryDirectory() as td:
        test_synthesize_passes_broker_and_tools(Path(td))
    print("ok")

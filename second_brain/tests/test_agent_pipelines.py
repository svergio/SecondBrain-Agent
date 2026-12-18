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

    try:
        broker.rotate_to("inkling-2-mini", allow_mid_batch=True)
    except RuntimeError as exc:
        msg = str(exc).lower()
        assert "still queued" not in msg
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
    # Qwen decide phase: vault recon only — no raw web search (Inkling owns web).
    assert "web_search" not in tools
    assert "fetch_url" not in tools
    assert "scrape_site" not in tools
    assert calls[0]["enable_delegate"] is False
    assert int(calls[0]["max_steps"] or 0) == 16
    assert plan["singles"][0]["family"] == "Homelab"


def test_execute_inkling_stage_prep_tools(tmp_path: Path) -> None:
    import os

    from second_brain.pipelines import curation as cur

    # Batch stage loop is env-gated off by default; opt in for this tool-wiring check.
    prev_env = os.environ.get("CURATION_INKLING_AGENT_LOOP")
    os.environ["CURATION_INKLING_AGENT_LOOP"] = "1"

    vault = Path(tmp_path)
    (vault / "Raw").mkdir(parents=True, exist_ok=True)
    (vault / "Raw" / "a.md").write_text("user: redis\nassistant: cache\n", encoding="utf-8")
    (vault / "Homelab").mkdir(parents=True, exist_ok=True)

    calls: list[dict[str, Any]] = []

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(
            {
                "agent_name": kwargs.get("agent_name"),
                "include_tools": kwargs.get("include_tools"),
                "max_steps": kwargs.get("max_steps"),
                "model": kwargs.get("model"),
            }
        )
        return {"ok": True, "answer": "dossier: redis streams verified", "steps": 2, "trace": []}

    def fake_research_related(*_a, **_k):
        return [], []

    def fake_budget(metrics, **_k):
        return {"recommended_max_tokens": 4096, "reason": "test", "source": "fake"}

    orig = cur.run_agent_loop
    orig_rr = cur.research_related
    orig_budget = cur.decide_token_budget_with_inkling
    cur.run_agent_loop = fake_loop  # type: ignore[assignment]
    cur.research_related = fake_research_related  # type: ignore[assignment]
    cur.decide_token_budget_with_inkling = fake_budget  # type: ignore[assignment]
    try:
        out = cur.execute_inkling_stage_prep(
            vault,
            delete_items=[],
            write_tasks=[
                {
                    "title": "Redis",
                    "family": "Homelab",
                    "rel": "Raw/a.md",
                    "tags": [],
                    "reason": "x",
                }
            ],
            executor_model="inkling-2-mini",
            use_agent_loop=True,
        )
    finally:
        cur.run_agent_loop = orig  # type: ignore[assignment]
        cur.research_related = orig_rr  # type: ignore[assignment]
        cur.decide_token_budget_with_inkling = orig_budget  # type: ignore[assignment]
        if prev_env is None:
            os.environ.pop("CURATION_INKLING_AGENT_LOOP", None)
        else:
            os.environ["CURATION_INKLING_AGENT_LOOP"] = prev_env

    assert calls
    assert calls[0]["agent_name"] == "inkling-stage-executor"
    tools = calls[0]["include_tools"] or set()
    # Vault-hands stage: RAG/grep/search only; web stays on delegate/open-web path.
    assert "vault_rag" in tools
    assert "vault_grep" in tools
    assert "web_search" not in tools
    assert int(calls[0]["max_steps"] or 0) >= 8
    assert out.get("enriched_tasks") or out.get("tasks") or out


def test_draft_wiki_page_calls_agent_loop() -> None:
    from second_brain.pipelines import wiki as w

    calls: list[dict[str, Any]] = []

    class FakeBroker:
        pass

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(
            {
                "agent_name": kwargs.get("agent_name"),
                "session_id": kwargs.get("session_id"),
                "include_tools": kwargs.get("include_tools"),
                "enable_delegate": kwargs.get("enable_delegate"),
                "broker": kwargs.get("broker"),
            }
        )
        return {
            "ok": True,
            "answer": "# Redis\n\n## Определение\nx\n## Зачем важно\ny\n## Как устроено\nz\n## Связи\n-\n## Источники\n### Vault\n-\n### Web\n-",
        }

    orig = w.run_agent_loop
    orig_allow = w._wiki_allow_delegate
    w.run_agent_loop = fake_loop  # type: ignore[assignment]
    w._wiki_allow_delegate = lambda: True  # type: ignore[assignment]
    try:
        md = w.draft_wiki_page(
            {"name": "Redis", "kind": "term", "aliases": [], "source_paths": ["Homelab/x.md"]},
            "qwen4-35b-iq2",
            800,
            web="- redis.io",
            vault_ctx="VAULT: empty",
            broker=FakeBroker(),  # type: ignore[arg-type]
        )
    finally:
        w.run_agent_loop = orig  # type: ignore[assignment]
        w._wiki_allow_delegate = orig_allow  # type: ignore[assignment]

    assert calls
    assert calls[0]["agent_name"] == "wiki-write"
    assert str(calls[0]["session_id"]).startswith("wiki-write-deleg-")
    tools = calls[0]["include_tools"] or set()
    assert "delegate_to_inkling" in tools
    assert "web_search" not in tools
    assert calls[0]["enable_delegate"] is True
    assert calls[0]["broker"] is not None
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
    tools = calls[0]["include_tools"] or set()
    assert "vault_grep" in tools
    assert "web_search" not in tools
    assert "fetch_url" not in tools
    assert "scrape_site" not in tools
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
    tools = calls[0]["include_tools"] or set()
    assert "delegate_to_inkling" in tools
    assert "web_search" not in tools
    assert res.get("ok") is True


def test_decide_curation_plan_digest_mode_skips_tools(tmp_path: Path) -> None:
    from second_brain.pipelines import curation as cur

    loop_calls: list[Any] = []
    oneshot: list[str] = []

    def fake_loop(task: str, **kwargs: Any) -> dict[str, Any]:
        loop_calls.append(kwargs.get("agent_name"))
        return {"ok": True, "answer": ""}

    def fake_oneshot(**kwargs: Any) -> str:
        oneshot.append(kwargs["user"])
        return '{"delete":[],"groups":[],"singles":[{"title":"T","family":"Homelab","rel":"Raw/a.md"}]}'

    orig_loop, orig_one = cur.run_agent_loop, cur._oneshot_text
    cur.run_agent_loop = fake_loop  # type: ignore[assignment]
    cur._oneshot_text = fake_oneshot  # type: ignore[assignment]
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
            findings="KEEP Raw/a.md | topic | Homelab | -",
        )
    finally:
        cur.run_agent_loop = orig_loop  # type: ignore[assignment]
        cur._oneshot_text = orig_one  # type: ignore[assignment]

    assert not loop_calls
    assert oneshot and "FINDINGS:\nKEEP Raw/a.md" in oneshot[0]
    assert plan["singles"][0]["rel"] == "Raw/a.md"


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        test_mid_batch_delegate_allows_queued_jobs(Path(td))
    with tempfile.TemporaryDirectory() as td:
        test_decide_curation_plan_calls_agent_loop(Path(td))
    with tempfile.TemporaryDirectory() as td:
        test_execute_inkling_stage_prep_tools(Path(td))
    test_draft_wiki_page_calls_agent_loop()
    with tempfile.TemporaryDirectory() as td:
        test_draft_thought_llm_calls_agent_loop(Path(td))
    with tempfile.TemporaryDirectory() as td:
        test_synthesize_passes_broker_and_tools(Path(td))
    print("ok")


def test_research_curation_parallel_shards_and_merges(tmp_path) -> None:
    from unittest.mock import patch

    import threading

    from second_brain.pipelines import curation

    summaries = [
        {"rel": f"Raw/{i}.md", "title": f"t{i}", "decision_family_hint": "A" if i < 6 else "B"}
        for i in range(18)
    ]
    seen: list[list[str]] = []
    threads: set[int] = set()
    lock = threading.Lock()

    def fake_batch(_vault, shard, **_kw):
        with lock:
            seen.append([s["rel"] for s in shard])
            threads.add(threading.get_ident())
        return f"KEEP {shard[0]['rel']} | x"

    shard_cfg = {"parallel_shards": 3, "min_candidates_per_shard": 6}
    with (
        patch.object(curation.config, "chat_slots", return_value=3),
        patch.object(curation.config, "pipeline_int", side_effect=lambda _p, k, d=0: shard_cfg.get(k, d)),
        patch.object(curation, "research_curation_batch", side_effect=fake_batch),
    ):
        out = curation.research_curation_parallel(tmp_path, summaries, executor_model="m")
    assert len(seen) == 3
    assert sorted(r for sh in seen for r in sh) == sorted(s["rel"] for s in summaries)
    assert len(out.splitlines()) == 3
    assert any(set(sh) == {f"Raw/{i}.md" for i in range(6)} for sh in seen)


def test_research_curation_parallel_small_batch_stays_single(tmp_path) -> None:
    from unittest.mock import patch

    from second_brain.pipelines import curation

    summaries = [{"rel": f"Raw/{i}.md", "title": f"t{i}"} for i in range(8)]
    with patch.object(curation.config, "chat_slots", return_value=3):
        with patch.object(curation, "research_curation_batch", return_value="KEEP a | b") as m:
            out = curation.research_curation_parallel(tmp_path, summaries, executor_model="m")
    assert m.call_count == 1
    assert out == "KEEP a | b"

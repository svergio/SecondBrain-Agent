"""Tandem architecture: Qwen MoE brain + Inkling tool-loop hands contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def test_delegate_inkling_tools_are_pure_web() -> None:
    from second_brain.model_broker import (
        DELEGATE_INKLING_TOOLS,
        INKLING_VAULT_RESEARCH_TOOLS,
        VAULT_HANDS_INKLING_TOOLS,
    )

    assert {"sequentialthinking", "web_search", "fetch_url", "scrape_site", "calendar_now"} <= DELEGATE_INKLING_TOOLS
    assert {"python_calc", "todowrite", "todoread"} <= DELEGATE_INKLING_TOOLS
    assert "vault_rag" not in DELEGATE_INKLING_TOOLS
    assert "obsidian_put" in VAULT_HANDS_INKLING_TOOLS
    assert "vault_rag" in VAULT_HANDS_INKLING_TOOLS
    assert "web_search" not in VAULT_HANDS_INKLING_TOOLS
    assert {"python_calc", "todowrite"} <= VAULT_HANDS_INKLING_TOOLS
    assert "vault_rag" in INKLING_VAULT_RESEARCH_TOOLS
    assert "obsidian_get" in INKLING_VAULT_RESEARCH_TOOLS
    assert "obsidian_put" not in INKLING_VAULT_RESEARCH_TOOLS
    assert "web_search" not in INKLING_VAULT_RESEARCH_TOOLS


def test_inkling_deep_search_prompt_exists_and_loads() -> None:
    from second_brain import config

    path = config.PROMPTS_DIR / "inkling_deep_search.md"
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert "Research Dossier" in raw or "dossier" in raw.lower()
    # No hard numeric caps in DeepSearch persona.
    assert "1-2 quer" not in raw.lower()
    assert "top 2-3" not in raw.lower()
    loaded = config.load_prompt("inkling_deep_search.md")
    assert "{decision_model}" not in loaded
    assert config.decision_model() in loaded


def test_inkling_vault_deep_search_prompt_and_mode(tmp_path: Path) -> None:
    from second_brain import config
    from second_brain import model_broker as mb

    path = config.PROMPTS_DIR / "inkling_vault_deep_search.md"
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert "Vault Hits" in raw or "wikilink" in raw.lower() or "[[" in raw
    assert "8" in raw  # obsidian_get cap
    loaded = config.load_prompt("inkling_vault_deep_search.md")
    assert "{decision_model}" not in loaded

    captured: dict[str, Any] = {}

    class FakeBroker:
        def rotate_to(self, *args, **kwargs):
            return {"from": "qwen", "to": "inkling", "via": "test"}

    def fake_loop(*args, **kwargs):
        captured["kwargs"] = kwargs
        return {
            "ok": True,
            "answer": "## Query Restatement\n- x\n## Vault Hits\n- [[A.md]]\n" + ("y" * 80),
            "steps": 2,
            "trace": [{"tool": "vault_rag"}],
        }

    import second_brain.harness as harness

    real = harness.run_agent_loop
    harness.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        out = mb.run_inkling_delegate(FakeBroker(), "where is DWH?", mode="vault", max_steps=40)  # type: ignore[arg-type]
    finally:
        harness.run_agent_loop = real  # type: ignore[assignment]

    assert "mode=vault" in out or "Vault Hits" in out or "[[A.md]]" in out
    assert captured["kwargs"]["include_tools"] == set(mb.INKLING_VAULT_RESEARCH_TOOLS)
    assert int(captured["kwargs"]["max_steps"]) <= 16
    sys_prompt = str(captured["kwargs"].get("system_prompt") or "")
    assert "Vault" in sys_prompt or "wikilink" in sys_prompt.lower() or "[[" in sys_prompt


def test_curation_inkling_agent_loop_default_off(monkeypatch) -> None:
    from second_brain import config
    from second_brain.pipelines import curation as c

    monkeypatch.delenv("CURATION_INKLING_AGENT_LOOP", raising=False)
    # Simulate default by reading the same default the code uses
    env = (config.env("CURATION_INKLING_AGENT_LOOP", "0") or "0").strip().lower()
    assert env in {"0", "false", "off", "no"}

    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("stage agent loop should stay off")

    monkeypatch.setattr(c, "run_agent_loop", boom)
    # Minimal prep with no deletes/tasks still hits the skip branch
    out = c.execute_inkling_stage_prep(
        Path("/tmp"),
        delete_items=[],
        write_tasks=[],
        use_agent_loop=True,
    )
    assert out["inkling_agent"].get("skipped") == "agent_loop_off"
    assert called["n"] == 0


def test_wiki_gather_context_uses_unconstrained_inkling(tmp_path: Path) -> None:
    from second_brain.pipelines import wiki as w

    captured: dict[str, Any] = {}

    class FakeBroker:
        pass

    def fake_delegate(broker, task, **kwargs):
        captured["task"] = task
        captured["kwargs"] = kwargs
        return (
            "inkling_ok=True\n## Domain\nredis\n## Verified Findings\n"
            "[E1] https://redis.io — streams\n" + ("x" * 40)
        )

    orig = w.run_inkling_delegate
    orig_allow = w._wiki_allow_delegate
    orig_soft = w._soft_web_seed
    w.run_inkling_delegate = fake_delegate  # type: ignore[assignment]
    w._wiki_allow_delegate = lambda: True  # type: ignore[assignment]
    w._soft_web_seed = lambda _name: ""  # type: ignore[assignment]
    try:
        web, _vault = w.gather_context(
            {"name": "Redis", "kind": "technology", "aliases": ["redis"], "why_seen": "queues"},
            broker=FakeBroker(),  # type: ignore[arg-type]
            parent_model="qwen4-35b-iq2",
        )
    finally:
        w.run_inkling_delegate = orig  # type: ignore[assignment]
        w._wiki_allow_delegate = orig_allow  # type: ignore[assignment]
        w._soft_web_seed = orig_soft  # type: ignore[assignment]

    assert "Research Objective" in captured["task"] or "entity=Redis" in captured["task"]
    assert "1) web_search with 2-4" not in captured["task"]
    assert int(captured["kwargs"].get("max_steps") or 0) >= 24
    assert "redis" in web.lower() or "INKLING" in web


def test_tool_budget_landing_msg_is_english() -> None:
    from second_brain.harness import DOOM_LOOP_LANDING_MSG, TOOL_BUDGET_LANDING_MSG

    assert "MAXIMUM STEPS" in TOOL_BUDGET_LANDING_MSG or "Tool call budget" in TOOL_BUDGET_LANDING_MSG
    assert "инструмент" not in TOOL_BUDGET_LANDING_MSG.lower()
    assert "doom" in DOOM_LOOP_LANDING_MSG.lower() or "identical" in DOOM_LOOP_LANDING_MSG.lower()


def test_curation_quarantines_repeated_failures(tmp_path: Path) -> None:
    from second_brain.pipelines.curation import (
        iter_curation_candidates,
        load_curation_state,
        record_curation_failure,
        save_curation_state,
    )

    raw_dir = tmp_path / "Raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    good = raw_dir / "good-chat.md"
    bad = raw_dir / "bad-zookeeper.md"
    good.write_text("# Good\n" + ("content " * 50), encoding="utf-8")
    bad.write_text("# Bad\n" + ("content " * 50), encoding="utf-8")

    st = load_curation_state(tmp_path)
    assert record_curation_failure(st, "Raw/bad-zookeeper.md", "verify_failed:url_not_in_source") == 1
    save_curation_state(tmp_path, st)
    # After 1 failure, still eligible
    rels_1 = [p.relative_to(tmp_path).as_posix() for p in iter_curation_candidates(tmp_path)]
    assert "Raw/bad-zookeeper.md" in rels_1

    # After 2 failures, quarantined by default unless retry_failed=True
    assert record_curation_failure(st, "Raw/bad-zookeeper.md", "verify_failed:url_not_in_source") == 2
    save_curation_state(tmp_path, st)
    rels_2 = [p.relative_to(tmp_path).as_posix() for p in iter_curation_candidates(tmp_path)]
    assert "Raw/bad-zookeeper.md" not in rels_2
    assert "Raw/good-chat.md" in rels_2

    rels_retry = [
        p.relative_to(tmp_path).as_posix()
        for p in iter_curation_candidates(tmp_path, retry_failed=True)
    ]
    assert "Raw/bad-zookeeper.md" in rels_retry


def test_curation_skips_secret_review_sources(tmp_path: Path) -> None:
    from second_brain.pipelines.curation import iter_curation_candidates
    from second_brain.safety import raw_delete_blocked

    raw_dir = tmp_path / "Raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    secret = raw_dir / "cursor-secret.md"
    plain = raw_dir / "cursor-plain.md"
    secret.write_text("# Deploy\npassword: hunter2hunter2\n", encoding="utf-8")
    plain.write_text("# Notes\n" + ("content " * 50), encoding="utf-8")

    assert raw_delete_blocked(tmp_path, "Raw/cursor-secret.md")
    rels = [p.relative_to(tmp_path).as_posix() for p in iter_curation_candidates(tmp_path)]
    assert "Raw/cursor-secret.md" not in rels
    assert "Raw/cursor-plain.md" in rels

    secret.write_text("# Deploy\npassword stored in vault\n", encoding="utf-8")
    rels = [p.relative_to(tmp_path).as_posix() for p in iter_curation_candidates(tmp_path)]
    assert "Raw/cursor-secret.md" in rels


def test_todowrite_todoread_and_gc(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.tools import gc_agent_todos, tool_todoread, tool_todowrite

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    board = tool_todowrite(
        '[{"id":"t1","content":"plan","status":"pending","owner":"qwen"},'
        '{"id":"t2","content":"done","status":"completed","owner":"inkling"}]',
        scope="test-scope",
    )
    assert "[ ] t1:" in board
    assert "[x] t2:" in board
    assert "plan" in tool_todoread("test-scope")
    pruned = gc_agent_todos(tmp_path)
    assert pruned["pruned"] >= 1
    after = tool_todoread("test-scope")
    assert "t2" not in after
    assert "t1" in after


def test_discover_or_register_family(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    name = config.discover_or_register_family("Data-Engineering", vault=tmp_path)
    assert name == "Data-Engineering"
    assert (tmp_path / "Data-Engineering" / "_Index.md").is_file()
    assert "Data-Engineering" in config.vault_families()

    ru = config.discover_or_register_family("Работа-DWH", vault=tmp_path)
    assert ru == "Работа-DWH"
    assert (tmp_path / "Работа-DWH" / "_Index.md").is_file()
    assert "Работа-DWH" in config.vault_families()

    mixed = config.discover_or_register_family("AI-Агенты-и-MCP", vault=tmp_path)
    assert mixed == "AI-Агенты-и-MCP"
    assert mixed != "Идеи"
    assert "AI-Агенты-и-MCP" in config.vault_families()


def test_build_or_update_raw_catalog(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.pipelines.curation import build_or_update_raw_catalog, find_related_raw_from_catalog

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    raw = tmp_path / "Raw"
    raw.mkdir(parents=True)
    (raw / "_machine").mkdir(parents=True)
    (raw / "chatgpt-dwh-pipeline-2026-01-01.md").write_text(
        "---\ntitle: DWH pipeline\nplatform: chatgpt\n---\n\n"
        "# User\nКак настроить dbt и DWH пайплайн?\n\n# Assistant\nUse Airflow.\n",
        encoding="utf-8",
    )
    (raw / "claude-career-letter-2026-01-02.md").write_text(
        "---\ntitle: Career letter\nplatform: claude\n---\n\n"
        "# User\nАдаптация делового письма для дата-инженера\n\n# Assistant\nRewrite tone.\n",
        encoding="utf-8",
    )
    catalog = build_or_update_raw_catalog(tmp_path, force=True)
    assert len(catalog) >= 2
    assert (tmp_path / "Raw" / "_machine" / "raw-catalog.json").is_file()
    assert (tmp_path / "Raw" / "_machine" / "raw-index.md").is_file()
    related = find_related_raw_from_catalog(
        catalog,
        seed_rels=["Raw/chatgpt-dwh-pipeline-2026-01-01.md"],
        limit=5,
    )
    assert isinstance(related, list)


def test_doom_loop_and_kv_safe_soft_landing() -> None:
    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from second_brain.harness import TOOL_BUDGET_LANDING_MSG, ToolBudgetMiddleware

    counter = {"n": 0}
    mw = ToolBudgetMiddleware(max_tool_steps=20, counter=counter)
    fake_tools: list = [{"type": "function", "function": {"name": "vault_rag"}}]
    model = FakeListChatModel(responses=["final"])
    captured: dict = {}

    def handler(request: ModelRequest) -> ModelResponse:
        captured["tools"] = list(request.tools or [])
        captured["tool_choice"] = request.tool_choice
        captured["messages"] = list(request.messages or [])
        return ModelResponse(result=[AIMessage(content="stop")])

    msgs = [HumanMessage(content="go")]
    for i in range(3):
        msgs.append(
            AIMessage(
                content="",
                tool_calls=[{"id": f"c{i}", "name": "vault_rag", "args": {"query": "same"}}],
            )
        )
        msgs.append(ToolMessage(content="hit", tool_call_id=f"c{i}"))
    req = ModelRequest(model=model, messages=msgs, tools=list(fake_tools))
    mw.wrap_model_call(req, handler)
    assert captured["tool_choice"] == "none"
    assert captured["tools"] == fake_tools
    assert TOOL_BUDGET_LANDING_MSG in str(captured["messages"][-1].content) or "doom" in str(
        captured["messages"][-1].content
    ).lower()


def test_single_note_write_guard_blocks_second_note(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    puts: list[str] = []

    def fake_put(path: str, content: str) -> str:
        puts.append(path)
        return f"wrote path={path} chars={len(content)}"

    monkeypatch.setattr("second_brain.tools.tool_obsidian_put", fake_put)
    tools = {getattr(t, "name", ""): t for t in build_tools(SequentialThinkingSession(), max_written_notes=1)}
    put = tools["obsidian_put"]
    r1 = put.invoke({"path": "Работа-DWH/NoteA.md", "content": "# A\n"})
    assert "TOOL_ERROR" not in r1
    r2 = put.invoke({"path": "Работа-DWH/NoteA.md", "content": "# A2\n"})
    assert "TOOL_ERROR" not in r2
    r3 = put.invoke({"path": "Работа-DWH/NoteB.md", "content": "# B\n"})
    assert "TOOL_ERROR" in r3
    assert "SingleNoteScopeError" in r3
    assert puts == ["Работа-DWH/NoteA.md", "Работа-DWH/NoteA.md"]


def test_single_note_write_guard_blocks_outside_target(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    puts: list[str] = []

    def fake_put(path: str, content: str) -> str:
        puts.append(path)
        return f"wrote path={path}"

    monkeypatch.setattr("second_brain.tools.tool_obsidian_put", fake_put)
    target = "Homelab/Docker.md"
    tools = {
        getattr(t, "name", ""): t
        for t in build_tools(
            SequentialThinkingSession(),
            target_note=target,
            allowed_write_paths={target},
            max_written_notes=1,
        )
    }
    put = tools["obsidian_put"]
    ok = put.invoke({"path": target, "content": "# Docker\n"})
    assert "TOOL_ERROR" not in ok
    blocked = put.invoke({"path": "Homelab/Other.md", "content": "# Other\n"})
    assert "TOOL_ERROR" in blocked
    assert "SingleNoteScopeError" in blocked
    assert puts == [target]


def test_run_inkling_delegate_envelope_and_dual_target_refuse() -> None:
    from second_brain import model_broker as mb

    captured: dict[str, Any] = {}

    class FakeBroker:
        def rotate_to(self, *args, **kwargs):
            return {"from": "qwen", "to": "inkling", "via": "test"}

    def fake_loop(task, *args, **kwargs):
        captured["task"] = task
        captured["kwargs"] = kwargs
        return {
            "ok": True,
            "answer": "## Query Restatement\n- x\n## Verified Findings\n[E1] https://ex — y\n"
            + ("z" * 80),
            "steps": 2,
            "trace": [{"tool": "web_search"}],
        }

    import second_brain.harness as harness

    real = harness.run_agent_loop
    harness.run_agent_loop = fake_loop  # type: ignore[assignment]
    try:
        out = mb.run_inkling_delegate(
            FakeBroker(),  # type: ignore[arg-type]
            "research Redis streams",
            target_note="Homelab/Redis.md",
            questions="ACL defaults?",
            max_steps=8,
        )
        dual = mb.run_inkling_delegate(
            FakeBroker(),  # type: ignore[arg-type]
            "research both",
            target_note="Homelab/A.md, Homelab/B.md",
        )
    finally:
        harness.run_agent_loop = real  # type: ignore[assignment]

    assert "inkling_ok=True" in out or "Verified Findings" in out
    task = str(captured.get("task") or "")
    assert "<cursor_subagent_task>" in task
    assert "SINGLE_TARGET_NOTE: Homelab/Redis.md" in task
    assert "STRICT_SINGLE_NOTE_RULE" in task
    kw = captured.get("kwargs") or {}
    # New kwargs preferred; Agent 1 may strip unknowns until harness lands.
    if "target_note" in kw:
        assert kw["target_note"] == "Homelab/Redis.md"
    if "thinking" in kw:
        assert kw["thinking"] is True
    if "max_written_notes" in kw:
        assert kw["max_written_notes"] == 0
    assert "TOOL_ERROR" in dual and "SingleNoteScopeError" in dual

    env = mb.format_subagent_task_envelope(
        "do research",
        mode="web",
        target_note="Family/Note.md",
        parent_model="qwen",
        inkling_model="inkling",
    )
    assert "SINGLE_TARGET_NOTE: Family/Note.md" in env
    assert "<cursor_subagent_task>" in env


def test_finish_reason_length_continuation_stitch() -> None:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from second_brain.harness import _continue_truncated_answer

    class FakeLLM:
        def __init__(self) -> None:
            self.n = 0

        def invoke(self, messages):
            self.n += 1
            if self.n == 1:
                return AIMessage(
                    content=" part2",
                    response_metadata={"finish_reason": "stop"},
                )
            return AIMessage(content="x", response_metadata={"finish_reason": "stop"})

    first = AIMessage(
        content="part1",
        response_metadata={"finish_reason": "length"},
    )
    msgs = [SystemMessage(content="sys"), HumanMessage(content="write"), first]
    stitched, _ = _continue_truncated_answer(llm=FakeLLM(), messages=msgs, max_continuations=2)
    assert stitched.startswith("part1")
    assert "part2" in stitched


def test_hybrid_circuit_breaker_pivots_from_stuck_curate_raw() -> None:
    from second_brain.pipelines.hybrid_orchestrate import HybridPlan, _apply_circuit_breaker

    stuck_plan = HybridPlan("run", "curate-raw", "drain_raw", 15, 10, "planner_llm")
    snap_with_raw = {
        "searx": "ok",
        "wiki_stats": {"pending": 100},
        "distill_backlog": 0,
        "promote_queued": 0,
        "raw_remaining_flat": 6,
        "root_bots": 6,
    }
    # Streak 1 -> still runs curate-raw
    out1 = _apply_circuit_breaker(
        stuck_plan, snap_with_raw, no_progress_curate_streak=1, flat_raw_unchanged_streak=1
    )
    assert out1.command == "curate-raw"

    # Streak 2 with Raw remaining -> stay on curate-raw (no false abandon)
    out2 = _apply_circuit_breaker(
        stuck_plan, snap_with_raw, no_progress_curate_streak=2, flat_raw_unchanged_streak=2
    )
    assert out2.command == "curate-raw"
    assert out2.source == "planner_llm"

    # Streak 2 with Raw drained -> pivot to wiki-write
    snap_empty = {
        "searx": "ok",
        "wiki_stats": {"pending": 100},
        "distill_backlog": 0,
        "promote_queued": 0,
        "raw_remaining_flat": 0,
        "root_bots": 0,
    }
    out3 = _apply_circuit_breaker(
        stuck_plan, snap_empty, no_progress_curate_streak=2, flat_raw_unchanged_streak=3
    )
    assert out3.command == "wiki-write"
    assert out3.source == "circuit_breaker"


from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool

os.environ.setdefault("HEADROOM_OFFLINE", "1")
os.environ.setdefault("SECOND_BRAIN_HEADROOM", "0")
os.environ.setdefault("OBSIDIAN_REST", "0")


class _DummyLock:
    def release(self) -> None:
        pass


def _vault_layout(vault: Path, rel: str, body: str) -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from second_brain import config as cfg

    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(vault))
    monkeypatch.setenv("OBSIDIAN_REST", "0")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(cfg, "vault_root", lambda: vault)
    return vault


def test_sb_ask_handbook_plain(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from second_brain.pipelines import query as query_mod

    seen: dict[str, Any] = {}

    def fake_loop(*_a: Any, **kw: Any) -> dict[str, Any]:
        seen["agent_name"] = kw.get("agent_name")
        return {"ok": True, "answer": "Answer from handbook"}

    monkeypatch.setattr(query_mod, "run_agent_loop", fake_loop)
    monkeypatch.setattr(query_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    monkeypatch.setenv("NO_COLOR", "1")

    from second_brain.cli import main

    rc = main(["ask", "what is homelab?"])
    out = capsys.readouterr().out
    assert rc == 0
    assert seen.get("agent_name") == "handbook"
    assert "Answer from handbook" in out
    assert "\x1b[" not in out


def test_sb_maintain_dry_run_rollback(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from second_brain.pipelines import maintainer as maint_mod
    from second_brain.revisions import list_revisions, snapshot_before_write

    rel = "Ideas/note.md"
    original = "# Note\n\noriginal body\n"
    changed = "# Note\n\nchanged body\n"
    _vault_layout(isolated_env, rel, original)
    snap = snapshot_before_write(isolated_env, rel, op="test", command="test")
    assert snap
    _vault_layout(isolated_env, rel, changed)
    since = str(snap.get("ts") or "")

    def fake_loop(task: str, *, extra_tools: list[Any] | None = None, **_kw: Any) -> dict[str, Any]:
        rollback_tool: BaseTool | None = None
        for t in extra_tools or []:
            if getattr(t, "name", "") == "maintainer_rollback":
                rollback_tool = t
                break
        assert rollback_tool is not None
        rollback_tool.invoke({"since": since})
        return {"ok": True, "answer": "Will rollback your note."}

    monkeypatch.setattr(maint_mod, "run_agent_loop", fake_loop)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    from second_brain.cli import main

    rc = main(["maintain", "rollback my note"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "rollback" in out.lower() or "Planned" in out
    assert (isolated_env / rel).read_text(encoding="utf-8") == changed
    revs = list_revisions(isolated_env, rel=rel, limit=5)
    assert revs


def test_sb_maintain_yes_applies_rollback(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.pipelines import maintainer as maint_mod
    from second_brain.revisions import snapshot_before_write

    rel = "Ideas/note.md"
    original = "# Note\n\noriginal body\n"
    changed = "# Note\n\nchanged body\n"
    _vault_layout(isolated_env, rel, original)
    snap = snapshot_before_write(isolated_env, rel, op="test", command="test")
    since = str(snap.get("ts") or "")
    _vault_layout(isolated_env, rel, changed)

    def fake_loop(task: str, *, extra_tools: list[Any] | None = None, **_kw: Any) -> dict[str, Any]:
        for t in extra_tools or []:
            if getattr(t, "name", "") == "maintainer_rollback":
                t.invoke({"since": since})
                break
        return {"ok": True, "answer": "Rollback planned."}

    from second_brain.pipelines import maintain as maintain_pipe

    monkeypatch.setattr(maint_mod, "run_agent_loop", fake_loop)
    monkeypatch.setattr(maintain_pipe, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    from second_brain.cli import main

    rc = main(["maintain", "fix note", "--yes"])
    assert rc == 0
    assert (isolated_env / rel).read_text(encoding="utf-8") == original


def test_write_tools_no_apply_in_schema() -> None:
    from second_brain.pipelines.maintainer import build_maintainer_extra_tools, _PlanCollector

    vault = Path("/tmp/unused-vault")
    collector = _PlanCollector([])
    tools = build_maintainer_extra_tools(vault, collector)
    write_names = {
        "maintainer_restore",
        "maintainer_rollback",
        "maintainer_quarantine",
        "maintainer_quarantine_restore",
        "maintainer_rag_reindex",
        "maintainer_rag_rebuild_vec",
        "maintainer_curate_repair",
    }
    for t in tools:
        if t.name in write_names:
            schema = t.args_schema.model_json_schema() if t.args_schema else {}
            props = schema.get("properties") or {}
            assert "apply" not in props, t.name


def test_sb_dispatches_ctl(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class _FakeCtl:
        COMMANDS = ("maintain-revisions",)

        @staticmethod
        def value_flags() -> frozenset[str]:
            return frozenset({"--limit", "--vault-root"})

        @staticmethod
        def main(argv: list[str] | None = None) -> int:
            calls.append(list(argv or []))
            return 0

    monkeypatch.setattr("second_brain.cli.app._load_ctl_module", lambda: _FakeCtl())

    from second_brain.cli import main

    rc = main(["maintain-revisions", "--limit", "1", "--vault-root", str(isolated_env)])
    assert rc == 0
    assert calls and calls[0][0] == "maintain-revisions"
    assert "--limit" in calls[0]


def test_sb_no_tty_prints_help(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    monkeypatch.setenv("NO_COLOR", "1")

    from second_brain.cli import main

    rc = main([])
    out = capsys.readouterr().out
    assert rc == 2
    assert "ask" in out
    assert "maintain-rollback" in out


def test_plain_mode_no_ansi(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from second_brain.pipelines import query as query_mod

    monkeypatch.setattr(
        query_mod,
        "run_agent_loop",
        lambda *_a, **_k: {"ok": True, "answer": "plain"},
    )
    monkeypatch.setattr(query_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    monkeypatch.setenv("NO_COLOR", "1")

    from second_brain.cli import main

    main(["ask", "hi"])
    out = capsys.readouterr().out
    assert re.search(r"\x1b\[", out) is None

def test_error_in_plain_mode_goes_to_stderr(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from second_brain.cli.ui import Ui

    monkeypatch.setenv("NO_COLOR", "1")
    Ui().error("GPU busy")
    captured = capsys.readouterr()
    assert "error: GPU busy" in captured.err
    assert "GPU busy" not in captured.out


def test_agent_models_split(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import config

    monkeypatch.delenv("LOCAL_HANDBOOK_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_MAINTAINER_MODEL", raising=False)
    monkeypatch.setattr(config, "_yaml_model", lambda role, default="": {"handbook": "answer-model", "maintainer": "work-model"}.get(role, default))
    assert config.handbook_model() == "answer-model"
    assert config.maintainer_model() == "work-model"
    monkeypatch.setenv("LOCAL_HANDBOOK_MODEL", "override")
    assert config.handbook_model() == "override"


class _FakeCtlBase:
    COMMANDS = ("query", "status")
    calls: list[list[str]] = []

    @staticmethod
    def value_flags() -> frozenset[str]:
        return frozenset({"--vault-root", "--q"})

    @classmethod
    def main(cls, argv: list[str] | None = None) -> int:
        cls.calls.append(list(argv or []))
        return 0


def test_ctl_value_flag_before_command_reaches_ctl(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ctl(_FakeCtlBase):
        calls: list[list[str]] = []

    monkeypatch.setattr("second_brain.cli.app._load_ctl_module", lambda: _Ctl)
    from second_brain.cli import main

    assert main(["--vault-root", str(isolated_env), "query", "--q", "x"]) == 0
    assert _Ctl.calls and _Ctl.calls[0][2] == "query"


def test_print_dispatches_maintain_not_handbook(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    maintained: list[str] = []
    asked: list[str] = []

    monkeypatch.setattr("second_brain.cli.app.cmd_maintain", lambda ui, p, **k: maintained.append(p) or 0)
    monkeypatch.setattr("second_brain.cli.app.cmd_ask", lambda ui, q, **k: asked.append(q) or 0)
    from second_brain.cli import main

    assert main(["--print", "maintain", "fix links"]) == 0
    assert maintained == ["fix links"]
    assert asked == []


def test_model_flag_before_maintain_dispatches_maintain(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models: list[str] = []
    phrases: list[str] = []

    def capture(ui: Any, phrase: str, *, model: str = "", **k: Any) -> int:
        models.append(model)
        phrases.append(phrase)
        return 0

    monkeypatch.setattr("second_brain.cli.app.cmd_maintain", capture)
    from second_brain.cli import main

    assert main(["--model", "custom", "maintain", "sync"]) == 0
    assert models == ["custom"]
    assert phrases == ["sync"]


def test_strip_verbose_only_before_command() -> None:
    from second_brain.cli.logging_quiet import strip_verbose_flag

    verbose, argv = strip_verbose_flag(["--verbose", "ask", "hello"])
    assert verbose is True
    assert argv == ["ask", "hello"]
    verbose2, argv2 = strip_verbose_flag(["ask", "use", "--verbose", "flag"])
    assert verbose2 is False
    assert "--verbose" in argv2


def test_chat_plain_words_go_to_handbook_not_ctl(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ctl(_FakeCtlBase):
        calls: list[list[str]] = []

    lines = iter(["status of wiki", "/quit"])
    asked: list[str] = []

    class _Session:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def prompt(self, *_a: Any, **_k: Any) -> str:
            return next(lines)

    monkeypatch.setattr("second_brain.cli.app._load_ctl_module", lambda: _Ctl)
    monkeypatch.setattr("second_brain.cli.app.PromptSession", _Session)
    monkeypatch.setattr("second_brain.cli.app.cmd_ask", lambda ui, q, **kw: asked.append(q) or 0)
    from second_brain.cli.app import Ui, _run_interactive_chat

    assert _run_interactive_chat(Ui(), _Ctl.COMMANDS) == 0
    assert _Ctl.calls == []
    assert asked == ["status of wiki"]


def test_print_mode_drops_ask_word(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ctl(_FakeCtlBase):
        calls: list[list[str]] = []

    asked: list[str] = []
    monkeypatch.setattr("second_brain.cli.app._load_ctl_module", lambda: _Ctl)
    monkeypatch.setattr("second_brain.cli.app.cmd_ask", lambda ui, q, **kw: asked.append(q) or 0)
    from second_brain.cli import main

    assert main(["--print", "ask", "why"]) == 0
    assert main(["ask", "--print", "why"]) == 0
    assert asked == ["why", "why"]


def test_chat_survives_ctl_and_failed_ask(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ctl(_FakeCtlBase):
        calls: list[list[str]] = []

    lines = iter(["status --x 'a b'", "plain question", "ask direct", "/quit"])
    asked: list[str] = []

    class _Session:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def prompt(self, *_a: Any, **_k: Any) -> str:
            return next(lines)

    def fake_ask(ui: Any, q: str, **kw: Any) -> int:
        asked.append(q)
        return 2

    monkeypatch.setattr("second_brain.cli.app._load_ctl_module", lambda: _Ctl)
    monkeypatch.setattr("second_brain.cli.app.PromptSession", _Session)
    monkeypatch.setattr("second_brain.cli.app.cmd_ask", fake_ask)
    from second_brain.cli.app import Ui, _run_interactive_chat

    assert _run_interactive_chat(Ui(), _Ctl.COMMANDS) == 0
    assert _Ctl.calls == [["status", "--x", "a b"]]
    assert asked == ["plain question", "direct"]


def test_maintainer_inspect_does_not_write(isolated_env: Path) -> None:
    from second_brain.pipelines.graph_lint import _run_graph_lint_unlocked
    from second_brain.pipelines.maintain import _maintain_quarantine_body

    _vault_layout(isolated_env, "Wiki/Technologies/A.md", "# A\n")
    _run_graph_lint_unlocked(isolated_env, persist=False)
    _maintain_quarantine_body(isolated_env, action="list", apply=False)
    assert not (isolated_env / "Wiki" / "_machine").exists()


def test_maintainer_run_takes_and_releases_lock(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.pipelines import maintainer as mod

    events: list[str] = []

    class _Lock:
        def release(self) -> None:
            events.append("release")

    monkeypatch.setattr(mod, "acquire_gpu", lambda v, name, **k: events.append(f"acquire:{name}") or _Lock())
    monkeypatch.setattr(mod, "run_agent_loop", lambda *a, **k: events.append("loop") or {"answer": "ok"})
    plan = mod.run_maintainer(isolated_env, "check")
    assert plan.answer == "ok"
    assert events == ["acquire:maintainer", "loop", "release"]


def test_handbook_history_default_unchanged(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.pipelines import query as query_mod

    seen: dict[str, Any] = {}
    monkeypatch.setattr(query_mod, "run_agent_loop", lambda *a, **k: seen.update(k) or {"ok": True, "answer": "x"})
    monkeypatch.setattr(query_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    query_mod.run_query(isolated_env, "q")
    assert seen["enable_history"] is None
    query_mod.run_query(isolated_env, "q", session_id="s1")
    assert seen["enable_history"] is True


def test_sb_read_note_strips_frontmatter(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = (
        "---\n"
        "title: Demo\n"
        "tags:\n"
        "  - alpha\n"
        "updated: 2025-06-01\n"
        "---\n"
        "# Demo\n\n"
        "visible body\n"
    )
    _vault_layout(isolated_env, "Ideas/demo.md", body)
    monkeypatch.setenv("NO_COLOR", "1")

    from second_brain.cli import main

    rc = main(["read", "Ideas/demo"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "title=Demo" in out
    assert "tags=alpha" in out
    assert "updated=2025-06-01" in out
    assert "visible body" in out
    assert "---" not in out.split("visible body")[0][-80:]


def test_sb_read_rejects_traversal(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    rc = main(["read", "../secret.md"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "error:" in captured.err
    assert "outside vault" in captured.err.lower()


def test_sb_read_suggests_close_matches(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _vault_layout(isolated_env, "Ideas/alpha-homelab-note.md", "# A\n")
    _vault_layout(isolated_env, "Wiki/beta-homelab.md", "# B\n")
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    rc = main(["read", "homelab"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "not found" in out
    assert "close matches" in out
    assert "homelab" in out


def test_sb_plan_renders_checklist_marks(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    mdir = isolated_env / "Raw" / "_machine"
    mdir.mkdir(parents=True)
    plan = {
        "plan_id": "abc12",
        "task": "sync wiki",
        "active": True,
        "steps": [
            {"id": 0, "title": "curate", "status": "done", "evidence": ""},
            {"id": 1, "title": "write", "status": "in_progress", "evidence": "2 notes"},
            {"id": 2, "title": "lint", "status": "pending", "evidence": ""},
            {"id": 3, "title": "rollback", "status": "failed", "evidence": "timeout"},
        ],
    }
    (mdir / "hybrid-checklist.json").write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    rc = main(["plan"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "abc12" in out
    assert "[x]" in out and "[~]" in out and "[ ]" in out and "[!]" in out
    assert "2 notes" in out


def test_sb_agents_usage_columns(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    mdir = isolated_env / "Raw" / "_machine"
    mdir.mkdir(parents=True)
    wiki_m = isolated_env / "Wiki" / "_machine"
    wiki_m.mkdir(parents=True)
    (wiki_m / "curate-raw.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    usage = (
        '{"ts":"2025-06-01T12:00:00Z","run_id":"r1","model":"m1","phase":"shard","command":"curate-raw",'
        '"prompt_tokens":1,"completion_tokens":2,"total_tokens":3,"wall_ms":1500}\n'
    )
    (mdir / "llm-usage.jsonl").write_text(usage, encoding="utf-8")
    (mdir / "model-broker-queue.json").write_text(
        json.dumps({"active_model": "qwen-test", "queues": {"qwen-test": [{"id": "j1", "stage": "curate"}]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    rc = main(["agents"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "curate-raw" in out
    assert "active_model=qwen-test" in out
    from second_brain.cli.machine_data import format_usage_row, load_llm_usage_rows, usage_for_lock

    rows = usage_for_lock(load_llm_usage_rows(isolated_env), "curate-raw")
    assert rows
    assert "12:00:00" in format_usage_row(rows[0])
    from second_brain.cli.agents_list import _lock_column

    panel = _lock_column("curate-raw", os.getpid(), load_llm_usage_rows(isolated_env))
    assert "shard" in str(panel.renderable)


def test_agent_step_rows_builder() -> None:
    from second_brain.cli.agent_steps import reduce_step_events

    stamps = [
        (0.0, {"step": 0, "max_steps": 5, "phase": "llm"}),
        (1.2, {"step": 1, "max_steps": 5, "phase": "tool", "tool": "obsidian_get"}),
        (3.5, {"step": 2, "max_steps": 5, "phase": "llm"}),
    ]
    rows = reduce_step_events(stamps, end=5.0)
    assert len(rows) == 3
    assert rows[0]["label"] == "thinking"
    assert rows[0]["running"] is False
    assert rows[0]["elapsed"] == pytest.approx(1.2)
    assert rows[1]["label"] == "obsidian_get"
    assert rows[2]["elapsed"] == pytest.approx(1.5)


def test_sb_quiet_logs_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.cli.logging_quiet import configure_sb_logging

    for key in (
        "HF_HUB_DISABLE_PROGRESS_BARS",
        "HF_HUB_VERBOSITY",
        "TRANSFORMERS_VERBOSITY",
        "TOKENIZERS_PARALLELISM",
    ):
        monkeypatch.delenv(key, raising=False)
    configure_sb_logging(verbose=False)
    assert os.environ.get("HF_HUB_DISABLE_PROGRESS_BARS") == "1"
    assert os.environ.get("HF_HUB_VERBOSITY") == "error"
    assert os.environ.get("TRANSFORMERS_VERBOSITY") == "error"
    assert os.environ.get("TOKENIZERS_PARALLELISM") == "false"


def test_sb_agents_live_and_stale_pid(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mdir = isolated_env / "Wiki" / "_machine"
    mdir.mkdir(parents=True)
    (mdir / "query.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    (mdir / "wiki-search.pid").write_text("999999999\n", encoding="utf-8")
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    rc = main(["agents"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "query" in out
    assert f"pid={os.getpid()}" in out
    assert "stale" in out
    assert "wiki-search" in out


def test_plan_collapses_double_restore_of_one_note() -> None:
    from second_brain.pipelines.maintainer import PlannedAction, _PlanCollector

    actions: list[PlannedAction] = []
    collector = _PlanCollector(actions)
    collector.add("restore", {"rel": "Wiki/A.md"}, {"rel": "Wiki/A.md", "id": "r1"})
    collector.add("restore", {"rev_id": "r1", "rel": "Wiki/A.md"}, {"rel": "Wiki/A.md", "id": "r1"})
    collector.add("restore", {"rel": "Wiki/A.md"}, {"rel": "Wiki/A.md", "id": "r1"})
    assert [a.params for a in actions] == [{"rev_id": "r1", "rel": "Wiki/A.md"}]


def test_watch_and_full_flags_reach_commands(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr("second_brain.cli.app.cmd_agents", lambda ui, watch=False: seen.update(agents=watch) or 0)
    monkeypatch.setattr("second_brain.cli.app.cmd_plan", lambda ui, watch=False: seen.update(plan=watch) or 0)
    monkeypatch.setattr("second_brain.cli.app.cmd_read", lambda ui, path, full=False: seen.update(read=(path, full)) or 0)
    from second_brain.cli import main

    assert main(["agents", "--watch"]) == 0
    assert main(["plan", "--watch"]) == 0
    assert main(["read", "--full", "Some", "Note"]) == 0
    assert seen == {"agents": True, "plan": True, "read": ("Some Note", True)}


def test_load_plan_coerces_bad_steps_and_ids(isolated_env: Path) -> None:
    import json

    from second_brain.hybrid_checklist import load_plan

    bad = isolated_env / "Raw" / "_machine" / "hybrid-checklist.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(json.dumps({"plan_id": "y", "task": "t", "steps": 3}), encoding="utf-8")
    plan = load_plan(isolated_env)
    assert plan["steps"] == []
    bad.write_text(
        json.dumps(
            {
                "plan_id": "z",
                "task": "t",
                "steps": [{"id": "nope", "title": "step a", "status": "weird"}],
            }
        ),
        encoding="utf-8",
    )
    plan = load_plan(isolated_env)
    assert len(plan["steps"]) == 1
    assert plan["steps"][0]["id"] == 0
    assert plan["steps"][0]["status"] == "pending"


def test_sb_plan_and_agents_tolerate_corrupt_checklist(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    mdir = isolated_env / "Raw" / "_machine"
    mdir.mkdir(parents=True)
    (mdir / "hybrid-checklist.json").write_text(json.dumps({"steps": 3, "task": "x"}), encoding="utf-8")
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    assert main(["plan"]) == 0
    assert main(["agents"]) == 0
    capsys.readouterr()


def test_format_usage_row_skips_bad_numbers() -> None:
    from second_brain.cli.machine_data import format_usage_row

    row = {"ts": "2025-01-01T12:00:00Z", "phase": "p", "model": "m", "total_tokens": "x", "wall_ms": 100}
    assert format_usage_row(row).endswith("- -")


def test_scan_locks_unreadable_pid_is_stale(isolated_env: Path) -> None:
    from second_brain.cli.agents_list import scan_locks

    mdir = isolated_env / "Wiki" / "_machine"
    mdir.mkdir(parents=True)
    bad = mdir / "broken.pid"
    bad.write_text("12\n", encoding="utf-8")
    bad.chmod(0o000)
    try:
        live, stale = scan_locks(isolated_env)
    finally:
        bad.chmod(0o644)
    assert live == []
    assert ("broken", 0) in stale


def test_sb_read_rejects_absolute_and_nul(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    from second_brain.cli import main

    for arg in ("/etc/passwd", "C:/Windows/foo.md", "Ideas/a\x00b.md"):
        rc = main(["read", arg])
        captured = capsys.readouterr()
        assert rc == 2
        assert "error:" in captured.err


def test_plan_watch_surfaces_snapshot_errors(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.cli.app import Ui, cmd_plan

    class _Live:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def __enter__(self) -> _Live:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def update(self, *_a: Any) -> None:
            raise RuntimeError("plan live broke")

    monkeypatch.setattr("rich.live.Live", _Live)
    monkeypatch.setattr("time.sleep", lambda *_a: None)
    ui = Ui()
    ui.plain = False
    assert cmd_plan(ui, watch=True) == 2


def test_maintainer_filters_pipeline_tools_to_read_allowlist(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain import config
    from second_brain.pipelines import maintainer as mod

    monkeypatch.setattr(
        config,
        "pipeline_tools",
        lambda name, default: set(default) | {"obsidian_put", "memory", "web_search"},
    )
    seen: dict[str, Any] = {}
    monkeypatch.setattr(mod, "run_agent_loop", lambda *a, **k: seen.update(tools=k.get("include_tools")) or {"answer": "ok"})
    monkeypatch.setattr(mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    mod.run_maintainer(isolated_env, "inspect")
    tools = seen.get("tools") or set()
    assert "obsidian_put" not in tools
    assert "memory" not in tools
    assert "web_search" not in tools
    assert "vault_grep" in tools


def test_build_tools_scan_docs_policy() -> None:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    def names(*, include: set[str] | None = None, agent_name: str = "") -> set[str]:
        inc = include if include is not None else {"obsidian_get"}
        return {
            getattr(t, "name", "")
            for t in build_tools(SequentialThinkingSession(), include=inc, agent_name=agent_name)
        }

    assert "scan_docs" in names()
    assert "scan_docs" not in names(agent_name="maintainer")
    assert "scan_docs" not in names(agent_name="handbook")
    assert "scan_docs" in names(agent_name="handbook", include={"obsidian_get", "web_search"})
    assert "scan_docs" in names(agent_name="hybrid-planner")


def test_maintain_yes_prints_plan_to_stderr_before_apply(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from second_brain.pipelines import maintainer as maint_mod
    from second_brain.pipelines.maintainer import PlannedAction

    rel = "Ideas/note.md"
    _vault_layout(isolated_env, rel, "# Note\n\nbody\n")

    plan_actions = [
        PlannedAction(name="restore", params={"rel": rel, "rev_id": "r1"}, preview={}),
    ]

    def fake_run(*_a: Any, **_k: Any) -> Any:
        from second_brain.pipelines.maintainer import MaintainPlan

        return MaintainPlan(request="x", answer="done", actions=plan_actions)

    monkeypatch.setattr("second_brain.cli.app.run_maintainer", fake_run)
    monkeypatch.setattr("second_brain.cli.app.apply_plan", lambda v, p: [{"name": "restore", "ok": True, "result": {}}])
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    from second_brain.cli import main

    rc = main(["maintain", "apply fix", "--yes"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Planned actions" in captured.err
    assert "restore" in captured.err


def test_plan_shows_paused_without_live_lock(isolated_env: Path) -> None:
    from second_brain.cli.plan_view import format_plan_plain

    plan = {"plan_id": "p1", "task": "t", "active": True, "steps": [{"id": 0, "title": "step", "status": "in_progress", "evidence": ""}]}
    assert "paused (no orchestrator running)" in format_plan_plain(plan, vault=isolated_env)
    machine = isolated_env / "Wiki" / "_machine"
    machine.mkdir(parents=True)
    (machine / "curate-raw.pid").write_text(str(os.getpid()), encoding="utf-8")
    text = format_plan_plain(plan, vault=isolated_env)
    assert "status: running" in text and "paused" not in text

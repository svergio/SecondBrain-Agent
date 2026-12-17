from pathlib import Path

from second_brain.hybrid_checklist import (
    evidence_from_cycle_result,
    fingerprint,
    format_checklist,
    load_plan,
    mark_in_progress_result,
    plan_update,
    plan_write,
)
from second_brain.pipelines.hybrid_orchestrate import (
    PLANNER_AGENT_TOOLS,
    checklist_command_blocked,
)
from second_brain.pipelines.planner_context import build_planner_context
from second_brain.tools import tool_plan_read_, tool_plan_update_, tool_plan_write_


def test_plan_write_update_format(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    plan = plan_write(
        ["drain flat Raw via curate-raw", "wiki-search batch", "wiki-write pending"],
        task="night drain",
        vault=tmp_path,
    )
    assert plan["active"] is True
    assert len(plan["steps"]) == 3
    md = format_checklist(plan)
    assert "[ ] 0: drain flat Raw via curate-raw" in md
    assert "night drain" in md

    updated = plan_update(0, "in_progress", evidence="starting", vault=tmp_path)
    assert updated is not None
    assert updated["steps"][0]["status"] == "in_progress"
    md2 = format_checklist(vault=tmp_path)
    assert "[~] 0:" in md2
    assert fingerprint(vault=tmp_path) == "0:in_progress|1:pending|2:pending"

    plan_update(1, "in_progress", vault=tmp_path)
    again = load_plan(tmp_path)
    assert again["steps"][0]["status"] == "pending"
    assert again["steps"][1]["status"] == "in_progress"


def test_mark_in_progress_result_and_tools(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    plan_write(["a", "b"], vault=tmp_path)
    plan_update(0, "in_progress", vault=tmp_path)
    marked = mark_in_progress_result(
        ok=True,
        evidence=evidence_from_cycle_result("curate-raw", {"ok": True, "written": ["x"]}),
        vault=tmp_path,
    )
    assert marked is not None
    assert marked["steps"][0]["status"] == "done"
    assert "wrote=1" in marked["steps"][0]["evidence"]

    board = tool_plan_write_(["one", "two"], task="t")
    assert "[ ] 0: one" in board
    assert "[~]" in tool_plan_update_(0, "in_progress")
    assert "one" in tool_plan_read_()


def test_checklist_command_blocked_streak(tmp_path: Path) -> None:
    plan_write(["wiki-search batch"], vault=tmp_path)
    fp = fingerprint(vault=tmp_path)
    assert not checklist_command_blocked(
        tmp_path,
        "wiki-search",
        last_command="wiki-search",
        command_streak=2,
        last_fp=fp,
    )
    assert checklist_command_blocked(
        tmp_path,
        "wiki-search",
        last_command="wiki-search",
        command_streak=3,
        last_fp=fp,
    )
    plan_update(0, "in_progress", vault=tmp_path)
    assert not checklist_command_blocked(
        tmp_path,
        "wiki-search",
        last_command="wiki-search",
        command_streak=3,
        last_fp=fp,
    )


def test_planner_context_includes_checklist(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    (tmp_path / "Raw" / "_machine").mkdir(parents=True)
    plan_write(["hubs-update after wiki"], task="graph", vault=tmp_path)
    text = build_planner_context(tmp_path, metrics={"searx": "ok"})
    assert "Hybrid checklist" in text
    assert "hubs-update after wiki" in text


def test_planner_agent_tools_include_plan_checkboxes() -> None:
    assert {"plan_write_", "plan_update_", "plan_read_", "todowrite", "todoread"} <= PLANNER_AGENT_TOOLS
    assert "obsidian_put" not in PLANNER_AGENT_TOOLS
    assert "vault_delete_safe" not in PLANNER_AGENT_TOOLS

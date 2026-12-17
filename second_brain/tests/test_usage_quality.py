from __future__ import annotations

from pathlib import Path

from second_brain.hybrid_checklist import evidence_from_cycle_result
from second_brain.llm_usage import (
    configure_usage_log,
    normalize_model_id,
    record_usage_row,
    totals_snapshot,
)
from second_brain.curation_quality import append_quality_row, default_quality_path


def test_normalize_model_id_gguf_path() -> None:
    raw = r"G:\hf-gguf\swap-catalog\Qwen4-35B-A3B\UD-IQ2_XXS\Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf"
    assert normalize_model_id(raw) == "qwen4-35b-iq2"
    assert normalize_model_id("inkling-2-mini") == "inkling-2-mini"


def test_usage_by_phase_and_wall(tmp_path: Path, monkeypatch) -> None:
    import second_brain.llm_usage as u

    monkeypatch.setenv("SECOND_BRAIN_USAGE_LOG", "1")
    machine = tmp_path / "Raw" / "_machine"
    machine.mkdir(parents=True)
    # Reset process totals for isolation
    with u._lock:
        u._totals = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "calls": 0,
            "by_model": {},
            "by_phase": {},
        }
        u._log_path = None
        u._run_id = "test-run"
    configure_usage_log(tmp_path, run_id="test-run")
    record_usage_row(
        model=r"G:\hf-gguf\Qwen4-35B\file.gguf",
        phase="curate-write",
        command="curate-raw",
        prompt_tokens=10,
        completion_tokens=5,
        wall_ms=1234,
    )
    snap = totals_snapshot()
    assert snap["by_phase"]["curate-write"]["calls"] == 1
    assert snap["by_model"]["qwen4-35b-iq2"]["total_tokens"] == 15
    lines = (tmp_path / "Raw" / "_machine" / "llm-usage.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert '"wall_ms": 1234' in lines[-1]
    assert '"phase": "curate-write"' in lines[-1]


def test_curation_quality_and_checklist_evidence(tmp_path: Path) -> None:
    append_quality_row(
        tmp_path,
        {
            "ok": True,
            "dest_rel": "Работа-DWH/SQL.md",
            "family": "Работа-DWH",
            "sources_n": 2,
            "deleted_raw": 2,
            "repaired": False,
            "agent_steps": 3,
            "tool_counts": {"vault_rag": 1},
        },
    )
    qpath = default_quality_path(tmp_path)
    assert qpath.is_file()
    assert (tmp_path / "Raw" / "_machine" / "curation-quality-summary.json").is_file()

    ev = evidence_from_cycle_result(
        "curate-raw",
        {
            "ok": True,
            "written": [
                {"dest_rel": "a.md", "sources": ["Raw/1.md", "Raw/2.md"], "repaired": True},
                {"dest_rel": "b.md", "sources": ["Raw/3.md"]},
            ],
            "deleted_noise": [{"rel": "Raw/x.md"}],
            "failed": [{"problems": ["missing_h1"]}],
            "llm_usage": {"totals": {"total_tokens": 9001}},
        },
    )
    assert "wrote=2" in ev
    assert "sources=3" in ev
    assert "repaired=1" in ev
    assert "deleted=1" in ev
    assert "verify_fail=1" in ev
    assert "tokens≈9001" in ev


def test_vault_deep_search_tool_registered() -> None:
    from second_brain.thinking import SequentialThinkingSession
    from second_brain.tools import build_tools

    class FakeBroker:
        pass

    tools = build_tools(
        SequentialThinkingSession(),
        include={"delegate_to_inkling", "vault_deep_search", "vault_rag"},
        enable_delegate=True,
        broker=FakeBroker(),
        parent_model="qwen4-35b-iq2",
    )
    names = {getattr(t, "name", None) for t in tools}
    assert "vault_deep_search" in names
    assert "delegate_to_inkling" in names

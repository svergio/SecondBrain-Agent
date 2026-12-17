from __future__ import annotations

from pathlib import Path

from second_brain import config
from second_brain.obsidian_format import ensure_frontmatter
from second_brain.pipelines.hybrid_orchestrate import (
    HybridPlan,
    _clamp_plan_paths,
    _distill_backlog,
    _guard_stop_plan,
    _idle_wiki_pending,
    _snapshot_has_work,
    _step_has_real_progress,
    fallback_plan,
)
from second_brain.pipelines.planner_context import build_planner_context
from second_brain.vault_grounding import guess_families


def _snap(**kwargs):
    base = {
        "busy": {},
        "wiki_stats": {"pending": 0},
        "distill_backlog": 0,
        "root_bots": 0,
        "promote_queued": 0,
        "searx": "ok",
        "raw_remaining_flat": 0,
        "raw_stats": {"review": 0, "failed": 0},
    }
    base.update(kwargs)
    return base


def test_idle_thresh_clamped(monkeypatch) -> None:
    monkeypatch.setenv("HYBRID_IDLE_WIKI_PENDING", "50")
    assert _idle_wiki_pending() == 0


def test_stop_guard_rewrites_when_wiki_pending() -> None:
    snap = _snap(wiki_stats={"pending": 33})
    plan = HybridPlan("stop", "", "idle", 0, 0, "stop_idle")
    out = _guard_stop_plan(plan, snap)
    assert out.action == "run"
    assert out.command == "wiki-write"


def test_distill_backlog_unknown_blocks_idle() -> None:
    snap = _snap(distill_backlog=None)
    assert _snapshot_has_work(snap) is True
    plan = HybridPlan("stop", "", "idle", 0, 0, "stop_idle")
    out = _guard_stop_plan(plan, snap)
    assert out.action != "stop"


def test_fallback_searx_down_pivots_off_wiki() -> None:
    snap = _snap(wiki_stats={"pending": 10}, searx="down")
    plan = fallback_plan(
        snap,
        exclude_commands={"wiki-search", "wiki-extract", "wiki-write", "wiki-audit"},
    )
    assert plan.command not in {
        "wiki-search",
        "wiki-extract",
        "wiki-write",
        "wiki-audit",
    }


def test_fallback_busy_gate_uses_full_busy_locks() -> None:
    snap = _snap(busy={"wiki-search": 123}, wiki_stats={"pending": 5})
    plan = fallback_plan(snap)
    assert plan.action == "wait"
    assert plan.reason == "gpu_busy"


def test_wiki_write_paths_folderish_cleared() -> None:
    plan = HybridPlan(
        "run",
        "wiki-write",
        "batch",
        8,
        8,
        "test",
        paths=["Wiki", "Homelab"],
    )
    out = _clamp_plan_paths(plan)
    assert out.paths == []


def test_promote_pick_bare_rewrites_family_review() -> None:
    plan = HybridPlan(
        "run",
        "promote-pick",
        "pick",
        5,
        5,
        "test",
        paths=["Homelab"],
    )
    out = _clamp_plan_paths(plan)
    assert out.command == "family-review"
    assert out.paths == ["Homelab"]


def test_step_progress_requires_explicit_ok() -> None:
    assert _step_has_real_progress("wiki-write", {}) is False
    assert _step_has_real_progress("wiki-write", {"ok": True}) is False
    assert _step_has_real_progress("wiki-write", {"ok": True, "queued": 2}) is True
    assert _step_has_real_progress("promote-pick", {"ok": True, "promoted_ok": 0}) is False
    assert _step_has_real_progress("promote-pick", {"ok": True, "promoted_ok": 1}) is True
    assert _step_has_real_progress("status", {"ok": True}) is True


def test_write_pipeline_timeouts_soft() -> None:
    for name in ("wiki_write", "curate_write", "thought_write"):
        assert 600.0 <= config.pipeline_timeout_sec(name) < 86400.0
    assert config.adaptive_chat_timeout_sec(pipeline="wiki_write", steps=50, input_chars=10**7) <= 7200.0


def test_guess_families_no_legacy_startups_ai(monkeypatch) -> None:
    monkeypatch.setattr(config, "vault_families", lambda: ["Homelab", "Работа-DWH"])
    names = guess_families("thinking about startups and AI labs for DWH")
    assert "Startups" not in names
    assert "AI" not in names
    assert "Работа-DWH" in names


def test_ensure_frontmatter_merges_existing() -> None:
    src = (
        "---\n"
        'title: "Old"\n'
        'family: "Homelab"\n'
        "as_of: 2026-01-01\n"
        "tags:\n"
        "  - homelab\n"
        "sources:\n"
        '  - "[[Raw/x.md]]"\n'
        "---\n\n# Old\n\nbody\n"
    )
    out = ensure_frontmatter(src, title="Old", tags=["gpu"])
    assert 'family: "Homelab"' in out
    assert "as_of: 2026-01-01" in out
    assert "gpu" in out
    assert "[[Raw/x.md]]" in out


def test_planner_context_separates_pending_and_failed(tmp_path: Path, monkeypatch) -> None:
    vault = Path(tmp_path)
    machine = vault / "Wiki" / "_machine"
    machine.mkdir(parents=True)
    (machine / "state.json").write_text(
        (
            '{"version":1,"items":{'
            '"a":{"name":"Alpha","status":"pending"},'
            '"b":{"name":"Beta","status":"failed"}'
            '},"stats":{}}'
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HYBRID_PLANNER_CTX_CHARS", "20000")
    monkeypatch.setenv("HYBRID_PLANNER_RAG_K", "0")
    text = build_planner_context(vault, metrics={"wiki_stats": {"pending": 1}})
    assert "Wiki pending (names)" in text
    assert "Wiki failed (names — not pending)" in text
    assert "Alpha" in text
    assert "Beta" in text


def test_distill_backlog_exception_is_unknown(tmp_path: Path, monkeypatch) -> None:
    from second_brain.pipelines import hybrid_orchestrate as ho

    monkeypatch.setattr(ho, "load_distill_state", lambda _v: {})
    monkeypatch.setattr(
        ho,
        "iter_cleaned_sources",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert _distill_backlog(Path(tmp_path)) is None


def test_wiki_schema_rejects_agent_report_with_backticked_headings() -> None:
    from second_brain.wiki_schema import required_headings, verify_wiki_markdown

    listed = "\n".join(f"{i}. `{h}` — todo" for i, h in enumerate(required_headings("technology"), 1))
    report = (
        "---\ntitle: X\n---\n\n# X\n\n## Summary of Work Completed\n\n"
        "I completed the research phase.\n\n## Remaining Tasks\n\n"
        f"{listed}\n\nPlease confirm and I will produce the complete page.\n"
    )
    probs = verify_wiki_markdown("technology", "X", report)
    assert any(p.startswith("missing:") for p in probs)
    assert any(p.startswith("agent_report:") for p in probs)


def test_wiki_schema_accepts_real_page() -> None:
    from second_brain.config import wiki_locale_labels
    from second_brain.wiki_schema import required_headings, verify_wiki_markdown

    labels = wiki_locale_labels()
    body = "# Tool\n\n" + "\n\n".join(
        f"{h}\n\ntext about the tool that is long enough." for h in required_headings("technology")
    )
    body += f"\n\n{labels['sources_vault']}\n\n- x\n"
    assert verify_wiki_markdown("technology", "Tool", body) == []


def test_sweep_empty_stubs_and_hub_creation(tmp_path: Path, monkeypatch) -> None:
    from second_brain.pipelines import hubs
    from second_brain.vault_hygiene import find_empty_stubs, sweep_empty_stubs

    vault = Path(tmp_path)
    (vault / "Wiki" / "Terms").mkdir(parents=True)
    (vault / "Wiki" / "Terms" / "SDC.md").write_text("", encoding="utf-8")
    (vault / "Wiki" / "Terms" / "Real.md").write_text("# Real\n\nbody text here\n", encoding="utf-8")
    (vault / "Raw" / "_machine").mkdir(parents=True)
    (vault / "Raw" / "_machine" / "keep.md").write_text("", encoding="utf-8")
    fam = vault / "Homelab"
    fam.mkdir()
    (fam / "Note.md").write_text("# Note\n\nbody\n", encoding="utf-8")
    (vault / "Entertainment").mkdir()
    (vault / "Entertainment" / "_HOME.md").write_text("", encoding="utf-8")
    (vault / "Entertainment" / "Game.md").write_text("# Game\n\nbody\n", encoding="utf-8")

    assert [p.name for p in find_empty_stubs(vault)] == ["SDC.md"]
    assert sweep_empty_stubs(vault, apply=False)["removed"] == []
    assert (vault / "Wiki" / "Terms" / "SDC.md").exists()

    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(vault))
    monkeypatch.setattr(config, "vault_families", lambda: ["Homelab", "Entertainment"])
    monkeypatch.setattr(hubs, "acquire_gpu", lambda *_a, **_k: type("L", (), {"release": lambda s: None})())
    monkeypatch.setattr(hubs, "write_vault_bases_and_canvas", lambda *_a, **_k: {})
    monkeypatch.setattr(
        hubs, "tool_obsidian_put", lambda rel, body: (vault / rel).write_text(body, encoding="utf-8")
    )

    dry = hubs.run_hubs_update(vault, apply=False)
    assert not (vault / "Homelab" / "_HOME.md").exists()
    assert any(i.get("reason") == "would_create_home" for i in dry["items"])

    out = hubs.run_hubs_update(vault, apply=True)
    assert "Homelab/_HOME.md" in out["created_homes"]
    assert "Entertainment/_HOME.md" in out["created_homes"]
    assert (vault / "Homelab" / "_HOME.md").read_text(encoding="utf-8").strip()
    assert (vault / "Entertainment" / "_HOME.md").read_text(encoding="utf-8").strip()
    assert not (vault / "Wiki" / "Terms" / "SDC.md").exists()
    assert (vault / "Wiki" / "Terms" / "Real.md").exists()
    assert (vault / "Raw" / "_machine" / "keep.md").exists()


def test_grounding_and_planner_explain_obsidian_stubs() -> None:
    from second_brain.vault_grounding import VAULT_QUIRKS, build_vault_grounding

    assert "0-byte" in VAULT_QUIRKS
    assert "0-byte" in build_vault_grounding("homelab")

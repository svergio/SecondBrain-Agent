from __future__ import annotations

from pathlib import Path

from second_brain.obsidian_format import (
    build_second_brain_base_yaml,
    ensure_frontmatter,
    normalize_priority,
    normalize_provenance,
)
from second_brain.pipelines.user_bio import PROFILE_REL, TIMELINE_REL, run_user_bio
from second_brain import config as sb_config
from second_brain.skills import (
    DECIDE_PRELOAD_DEFAULT,
    PLANNER_PRELOAD_DEFAULT,
    SECOND_BRAIN_SKILLS_ALLOWLIST,
    SUBAGENT_PRELOAD_DEFAULT,
    WRITE_PRELOAD_DEFAULT,
    discover_skills,
    load_skill,
    skills_root,
    with_skills,
)
from second_brain.temporal import (
    EVOLUTION_HEADING,
    embed_screenshot_into_note,
    ensure_evolution_section,
    find_family_project_note,
    merge_inplace_with_evolution,
    span_from_dates,
)
from second_brain.thought_parse import extract_source_date, extract_sys_meta


def test_extract_source_date_from_meta_and_filename(tmp_path: Path) -> None:
    meta = extract_sys_meta(
        "```md\nsys\nchat_mtime: 2026-11-03T12:00:00Z\nexported: 2026-12-01\n```\n"
    )
    assert meta.get("chat_mtime")
    assert extract_source_date(meta=meta) == "2026-11-03"

    named = tmp_path / "cursor-chat-2026-10-15.md"
    named.write_text("hello", encoding="utf-8")
    assert extract_source_date(path=named) == "2026-10-15"

    compact = tmp_path / "export-20261208T051620Z.md"
    compact.write_text("x", encoding="utf-8")
    assert extract_source_date(path=compact) == "2026-12-08"


def test_ensure_frontmatter_temporal_priority_provenance() -> None:
    body = "# Note\n\n> [!abstract] x\n\n## Задача\nDo the thing with enough detail for the verifier.\n"
    md = ensure_frontmatter(
        body,
        title="Note",
        family="Pet-Projects",
        source_date="2026-11-01",
        as_of="2026-12-01",
        priority="p1",
        provenance="originated",
        source_span="2026-10..2026-11",
    )
    assert "source_date: 2026-11-01" in md
    assert "as_of: 2026-12-01" in md
    assert "priority: p1" in md
    assert "priority/p1" in md
    assert 'provenance: "originated"' in md
    assert "source_span:" in md
    assert normalize_priority("P0") == "p0"
    assert normalize_provenance("ai_inferred") == "ai-inferred"
    assert normalize_provenance("nope") is None


def test_base_yaml_has_priority_timeline_view() -> None:
    yaml = build_second_brain_base_yaml()
    assert "note.priority" in yaml
    assert "note.source_date" in yaml
    assert "note.as_of" in yaml
    assert "note.provenance" in yaml
    assert "By Priority & Timeline" in yaml


def test_evolution_merge_preserves_history() -> None:
    old = (
        "---\ntitle: X\nas_of: 2026-11-01\n---\n\n# X\n\n"
        f"{EVOLUTION_HEADING}\n\n- **2026-11-01**: Firecrawl default.\n"
    )
    new = "---\ntitle: X\nas_of: 2026-12-01\n---\n\n# X\n\n> [!abstract] Scrapling now\n"
    merged = merge_inplace_with_evolution(
        old,
        new,
        as_of="2026-12-01",
        evolution_bullet="Scrapling default; Firecrawl reserved",
    )
    assert EVOLUTION_HEADING in merged
    assert "Firecrawl default" in merged
    assert "Scrapling default" in merged
    assert "as_of: 2026-12-01" in merged

    once = ensure_evolution_section("# Y\n", date="2026-12-11", bullet="first")
    twice = ensure_evolution_section(once, date="2026-12-11", bullet="first")
    assert twice.count("- **2026-12-11**: first") == 1


def test_span_from_dates() -> None:
    assert span_from_dates(["2026-11-01"]) == ("2026-11-01", None)
    assert span_from_dates(["2026-10-01", "2026-12-08"]) == ("2026-12-08", "2026-10-01..2026-12-08")


def test_user_bio_writes_profile_and_timeline(tmp_path: Path) -> None:
    fam = tmp_path / "Pet-Projects"
    fam.mkdir(parents=True)
    (fam / "LocalStack.md").write_text(
        ensure_frontmatter(
            "# LocalStack\n\n> [!abstract] Local LLM stack\n",
            title="LocalStack",
            family="Pet-Projects",
            priority="p0",
            source_date="2026-12-01",
            as_of="2026-12-01",
            provenance="originated",
        ),
        encoding="utf-8",
    )
    out = run_user_bio(tmp_path, dry_run=False)
    assert out["ok"] is True
    assert (tmp_path / PROFILE_REL).is_file()
    assert (tmp_path / TIMELINE_REL).is_file()
    profile = (tmp_path / PROFILE_REL).read_text(encoding="utf-8")
    assert "LocalStack" in profile
    assert "p0" in profile
    timeline = (tmp_path / TIMELINE_REL).read_text(encoding="utf-8")
    assert "2026-12" in timeline or "Priorities" in timeline


def test_embed_screenshot_and_find_project(tmp_path: Path) -> None:
    fam = tmp_path / "Homelab"
    fam.mkdir()
    note = fam / "llama-swap.md"
    note.write_text(
        ensure_frontmatter(
            "# llama-swap\n\n> [!abstract] router\n",
            title="llama-swap",
            family="Homelab",
            priority="p1",
            source_date="2026-11-01",
        ),
        encoding="utf-8",
    )
    found = find_family_project_note(tmp_path, "Homelab", topic_key="llama_swap", title="llama-swap")
    assert found == "Homelab/llama-swap.md"
    res = embed_screenshot_into_note(
        tmp_path,
        found,
        image_rel="Raw/скрины/ui.png",
        summary="Model list UI",
        points=["qwen loaded"],
        source_date="2026-12-10",
    )
    assert res["ok"] is True
    body = note.read_text(encoding="utf-8")
    assert "![[Raw/скрины/ui.png|600]]" in body
    assert "## Скриншоты" in body


def test_new_skills_discoverable_and_preload() -> None:
    root = skills_root()
    assert root == (sb_config.PACKAGE_ROOT / ".agents" / "skills").resolve()
    names = {s["name"] for s in discover_skills()}
    assert names == SECOND_BRAIN_SKILLS_ALLOWLIST
    assert "second-brain-pkm" in names
    assert "epistemic-temporal-memory" in names
    assert "agent-tool-discipline" in names
    assert "pstack-principles" in names
    assert "pstack-clean-code" in names
    assert "duckdb-analytics" not in names
    assert "jupyter-python" not in names
    assert "epistemic-temporal-memory" in WRITE_PRELOAD_DEFAULT
    assert "second-brain-pkm" in WRITE_PRELOAD_DEFAULT
    assert "pstack-clean-code" in WRITE_PRELOAD_DEFAULT
    assert "agent-tool-discipline" in PLANNER_PRELOAD_DEFAULT
    assert "pstack-principles" in PLANNER_PRELOAD_DEFAULT
    assert "agent-tool-discipline" in DECIDE_PRELOAD_DEFAULT
    assert "agent-tool-discipline" in SUBAGENT_PRELOAD_DEFAULT
    body = load_skill("epistemic-temporal-memory", max_chars=3000)
    assert "provenance" in body.lower()
    assert "Эволюция" in body or "source_date" in body
    ref_body = load_skill(
        "agent-tool-discipline",
        ref="poteto-principles.md",
        max_chars=2000,
    )
    assert "Attack the Premise" in ref_body or "Attack the premise" in ref_body
    system = with_skills(
        "BASE",
        [("agent-tool-discipline", "unslop-writing.md")],
        max_chars=3000,
    )
    assert system.startswith("BASE")
    assert "Unslop" in system or "throat-clearing" in system.lower()

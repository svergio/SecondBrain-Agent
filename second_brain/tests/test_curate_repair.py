from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from second_brain.thought_schema import _SECTION_PLACEHOLDER

EXPORT_STEM = "grok-Jutsu_Apple_320-e2feecc4-2026-11-03"
SCAFFOLD = f"""---
title: "Jutsu Apple"
family: "Homelab"
type: "merged-thought"
status: "active"
sources:
  - "[[Экспорты чатов/{EXPORT_STEM}]]"
---
# Jutsu Apple

## Статус задачи: прерван (максимум шагов достигнут)

## Задача
{_SECTION_PLACEHOLDER}

## Вывод
{_SECTION_PLACEHOLDER}
"""
GOOD = """---
title: "G.Skill RAM"
type: "merged-thought"
status: "active"
sources:
  - "[[Экспорты чатов/grok-gskill]]"
---
# G.Skill RAM

## Задача
Стабилизировать 48GB DDR5 на XMP.

## Вывод
Снизить частоту до 6000 и поднять VSOC.
"""
WIKI = """# Agentic AI

## Источники
- Из [[Homelab/Jutsu Apple]]: - `obsidian_list` по `Homelab/` подтверждена структура
- Из [[Homelab/G.Skill RAM]]: память и XMP
- Из [[Homelab/Удалённая заметка]]: старый контекст
"""
OLD_CONCEPT = "# Agentic AI\n\nCurated text before the bad overwrite.\n"


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    v = tmp_path / "Библиотека"
    (v / "Raw" / "_machine" / "revisions").mkdir(parents=True)
    (v / "Homelab").mkdir()
    (v / "Wiki" / "Concepts").mkdir(parents=True)
    (v / "Homelab" / "Jutsu Apple.md").write_text(SCAFFOLD, encoding="utf-8")
    (v / "Homelab" / "G.Skill RAM.md").write_text(GOOD, encoding="utf-8")
    (v / "Wiki" / "Concepts" / "Agentic AI.md").write_text(WIKI, encoding="utf-8")
    exports = tmp_path / "Экспорты чатов"
    exports.mkdir()
    (exports / f"{EXPORT_STEM}.md").write_text("user: HDD 320\nassistant: Jutsu Apple\n", encoding="utf-8")
    rev = v / "Raw" / "_machine" / "revisions"
    rid = "20261218T165150Z__1a153889__Agentic_AI"
    (rev / f"{rid}.md").write_text(OLD_CONCEPT, encoding="utf-8")
    (rev / f"{rid}.json").write_text(
        json.dumps({"id": rid, "rel": "Wiki/Concepts/Agentic AI.md", "op": "overwrite", "ts": "20261218T165150Z"}),
        encoding="utf-8",
    )
    state = {"version": 1, "deleted": [], "groups": [], "singles": [], "failed_attempts": {
        f"Raw/{EXPORT_STEM}.md": {"count": 2, "problems": ["thin"]}
    }}
    (v / "Raw" / "_machine" / "curation-state.json").write_text(json.dumps(state), encoding="utf-8")
    return v


def _tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha1(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_dry_run_reports_and_changes_nothing(vault: Path) -> None:
    from second_brain.pipelines.curate_repair import run_curate_repair

    before = _tree(vault.parent)
    report = run_curate_repair(vault, apply=False, revert_prefixes=["20261218T165150Z"])
    assert _tree(vault.parent) == before
    assert [n["rel"] for n in report["broken_notes"]] == ["Homelab/Jutsu Apple.md"]
    assert report["restore_raw"] == [f"Raw/{EXPORT_STEM}.md"]
    assert report["wiki_lines"] == {"Wiki/Concepts/Agentic AI.md": 2}
    assert report["revert"] == ["20261218T165150Z__1a153889__Agentic_AI"]


def test_apply_repairs_and_is_idempotent(vault: Path) -> None:
    from second_brain.pipelines.curate_repair import run_curate_repair

    first = run_curate_repair(vault, apply=True, revert_prefixes=["20261218T165150Z"])
    assert first["changed"] > 0
    assert (vault / "Raw" / f"{EXPORT_STEM}.md").is_file()
    assert 'status: "draft"' in (vault / "Homelab" / "Jutsu Apple.md").read_text(encoding="utf-8")
    assert 'status: "active"' in (vault / "Homelab" / "G.Skill RAM.md").read_text(encoding="utf-8")
    assert (vault / "Wiki" / "Concepts" / "Agentic AI.md").read_text(encoding="utf-8") == OLD_CONCEPT
    state = json.loads((vault / "Raw" / "_machine" / "curation-state.json").read_text(encoding="utf-8"))
    assert f"Raw/{EXPORT_STEM}.md" not in state["failed_attempts"]

    snapshot = _tree(vault.parent)
    second = run_curate_repair(vault, apply=True, revert_prefixes=["20261218T165150Z"])
    assert second["changed"] == 0
    assert _tree(vault.parent) == snapshot


def test_wiki_lines_from_broken_or_missing_notes_are_stripped(vault: Path) -> None:
    from second_brain.pipelines.curate_repair import run_curate_repair

    run_curate_repair(vault, apply=True, revert_prefixes=[])
    wiki = (vault / "Wiki" / "Concepts" / "Agentic AI.md").read_text(encoding="utf-8")
    assert "Jutsu Apple" not in wiki
    assert "Удалённая заметка" not in wiki
    assert "- Из [[Homelab/G.Skill RAM]]: память и XMP" in wiki

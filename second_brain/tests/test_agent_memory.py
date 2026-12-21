from __future__ import annotations

from pathlib import Path

import pytest

from second_brain import agent_memory
from second_brain.agent_memory import LIMITS, apply, read_entries, snapshot_block


@pytest.fixture
def vault(tmp_path) -> Path:
    profile = tmp_path / "Promotion/_User_Profile.md"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        "---\ntitle: P\n---\n\n# P\n\n## Стек\n\n- Локальные LLM через llama-swap\n\n"
        "## Карта по семействам\n\n- не попадает в USER.md\n",
        encoding="utf-8",
    )
    return tmp_path


def _file(vault: Path, target: str) -> Path:
    return vault / agent_memory.MEMORY_DIR_REL / agent_memory.FILES[target]


def test_user_memory_is_seeded_from_profile_head(vault) -> None:
    assert read_entries(vault, "user") == ["- Локальные LLM через llama-swap"]


def test_overflow_is_rejected_and_file_is_unchanged(vault) -> None:
    apply(vault, "add", "memory", "КЗ и РБ — разные карточки")
    before = _file(vault, "memory").read_bytes()
    with pytest.raises(ValueError, match="КЗ и РБ"):
        apply(vault, "add", "memory", "x" * LIMITS["memory"])
    assert _file(vault, "memory").read_bytes() == before


def test_replace_and_remove_target_one_entry(vault) -> None:
    apply(vault, "add", "memory", "CS2 карточки живут в new-ru-tech")
    apply(vault, "add", "memory", "VRAM фризы — Homelab")
    apply(vault, "replace", "memory", "CS2 карточки живут в Entertainment", old_text="CS2")
    apply(vault, "remove", "memory", old_text="VRAM")
    assert read_entries(vault, "memory") == ["CS2 карточки живут в Entertainment"]


def test_snapshot_does_not_change_within_a_run(vault) -> None:
    apply(vault, "add", "memory", "первое правило")
    snapshot = snapshot_block(vault)
    apply(vault, "add", "memory", "второе правило")
    assert "второе правило" not in snapshot
    assert "MEMORY: 14/2200 (0%)" in snapshot

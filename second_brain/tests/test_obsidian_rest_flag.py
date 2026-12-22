from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def tmp_vault(tmp_path: Path, monkeypatch) -> Path:
    vault = tmp_path / "vault"
    (vault / "Homelab").mkdir(parents=True)
    (vault / "Raw" / "_machine").mkdir(parents=True)
    (vault / "Raw").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(vault))
    monkeypatch.setenv("LOCAL_MINI_ROOTS", str(vault))
    return vault


def test_obsidian_rest_yaml_and_env_override(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    custom = tmp_path / "rest.yaml"
    custom.write_text("vault:\n  obsidian:\n    rest: false\n", encoding="utf-8")
    monkeypatch.setenv("SECOND_BRAIN_CONFIG", str(custom))
    monkeypatch.delenv("OBSIDIAN_REST", raising=False)
    config.invalidate_yaml_cache()
    assert config.obsidian_rest_enabled() is False

    monkeypatch.setenv("OBSIDIAN_REST", "1")
    assert config.obsidian_rest_enabled() is True

    monkeypatch.setenv("OBSIDIAN_REST", "0")
    assert config.obsidian_rest_enabled() is False


def test_obsidian_tools_use_files_when_rest_disabled(tmp_vault: Path, monkeypatch) -> None:
    from second_brain import tools as tools_mod

    monkeypatch.setenv("OBSIDIAN_REST", "0")
    called: list[str] = []

    def boom(*_a, **_k):
        called.append("urlopen")
        raise AssertionError("REST must stay unused")

    monkeypatch.setattr(tools_mod.urllib.request, "urlopen", boom)
    monkeypatch.setattr(tools_mod, "_best_effort_vault_rag_upsert", lambda *_a, **_k: None)

    rel = "Homelab/Note.md"
    put = tools_mod.tool_obsidian_put(rel, "# Note\n\nfrom disk\n")
    assert "fs-fallback" in put
    assert (tmp_vault / rel).read_text(encoding="utf-8") == "# Note\n\nfrom disk\n"

    got = tools_mod.tool_obsidian_get(rel)
    assert "from disk" in got
    listed = tools_mod.tool_obsidian_list("Homelab")
    assert "Note.md" in listed
    status = tools_mod.tool_obsidian_status()
    assert '"mode": "fs"' in status
    raw_rel = "Raw/scratch.md"
    tools_mod.tool_obsidian_put(raw_rel, "# Scratch\n")
    deleted = tools_mod.tool_vault_delete_safe(raw_rel)
    assert "fs-fallback" in deleted
    assert not (tmp_vault / raw_rel).exists()
    assert called == []

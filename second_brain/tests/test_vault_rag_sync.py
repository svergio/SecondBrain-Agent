from __future__ import annotations

from pathlib import Path

import pytest

from second_brain import config, vault_rag


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "vault"
    (root / "Homelab").mkdir(parents=True)
    monkeypatch.setattr(config, "vault_families", lambda *a, **k: ["Homelab"])
    monkeypatch.setattr(vault_rag, "embed_texts", lambda texts, model_name=None: ([[0.0] * 4 for _ in texts], "stub"))
    return root


def _note(vault: Path, name: str, body: str) -> Path:
    path = vault / "Homelab" / name
    path.write_text(f"# {name}\n\n{body}\n", encoding="utf-8")
    return path


def _indexed_paths() -> set[str]:
    conn = vault_rag.connect()
    try:
        return {r["path"] for r in conn.execute("SELECT DISTINCT path FROM chunks")}
    finally:
        conn.close()


def test_reindex_adds_missing_and_drops_deleted_notes(vault) -> None:
    keep = _note(vault, "keep.md", "proxmox cluster")
    gone = _note(vault, "gone.md", "old note")
    vault_rag.reindex(vault)
    assert _indexed_paths() == {"Homelab/keep.md", "Homelab/gone.md"}

    gone.unlink()
    _note(vault, "new.md", "fresh card")
    st = vault_rag.reindex(vault)

    assert _indexed_paths() == {"Homelab/keep.md", "Homelab/new.md"}
    assert st["dropped"] == 1 and st["indexed"] == 1
    assert keep.is_file()


def test_drop_path_removes_chunks(vault) -> None:
    _note(vault, "a.md", "text")
    vault_rag.reindex(vault)
    vault_rag.drop_path("Homelab/a.md")
    assert _indexed_paths() == set()


def test_inflected_russian_query_finds_other_word_form(vault) -> None:
    _note(vault, "net.md", "Настройки сети и маршрутизации")
    vault_rag.reindex(vault)
    hits = vault_rag.search(vault, "настройку", k=5, rerank=False)
    assert [h["path"] for h in hits] == ["Homelab/net.md"]


def test_search_skips_files_deleted_after_indexing(vault) -> None:
    path = _note(vault, "stale.md", "kubernetes ingress")
    vault_rag.reindex(vault)
    path.unlink()
    assert vault_rag.search(vault, "kubernetes", k=5, rerank=False) == []

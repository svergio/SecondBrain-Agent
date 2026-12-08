from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from second_brain.pipelines import maintain as maintain_mod
from second_brain.revisions import list_revisions, restore_revision, snapshot_before_write
from second_brain.safety import is_protected_vault_rel


@pytest.fixture
def tmp_vault(tmp_path: Path, monkeypatch) -> Path:
    vault = tmp_path / "vault"
    (vault / "Wiki" / "Terms").mkdir(parents=True)
    (vault / "Wiki" / "_machine" / "drafts").mkdir(parents=True)
    (vault / "Raw" / "_machine").mkdir(parents=True)
    (vault / "Homelab").mkdir(parents=True)
    (vault / "Важно").mkdir(parents=True)
    note = vault / "Wiki" / "Terms" / "MCP.md"
    note.write_text("# MCP\n\nold body\n", encoding="utf-8")
    (vault / "Wiki" / "_machine" / "drafts" / "tmp.md").write_text("# tmp\n", encoding="utf-8")
    (vault / "Важно" / "secret.md").write_text("# secret\n", encoding="utf-8")
    (vault / "Homelab" / "Note.md").write_text("# Note\n\nbody\n", encoding="utf-8")
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(vault))
    monkeypatch.setenv("LOCAL_MINI_ROOTS", str(vault))
    return vault


def test_snapshot_restore_roundtrip(tmp_vault: Path):
    rel = "Wiki/Terms/MCP.md"
    meta = snapshot_before_write(tmp_vault, rel, op="overwrite", command="wiki-write")
    assert meta is not None
    assert meta["rel"] == rel
    (tmp_vault / rel).write_text("# MCP\n\nnew body\n", encoding="utf-8")
    items = list_revisions(tmp_vault, rel=rel, limit=5)
    assert items
    out = restore_revision(tmp_vault, rev_id=str(items[0]["id"]), apply=True)
    assert out.get("ok")
    assert "old body" in (tmp_vault / rel).read_text(encoding="utf-8")


def test_protected_path_refused_snapshot(tmp_vault: Path):
    assert is_protected_vault_rel("Важно/secret.md")
    meta = snapshot_before_write(tmp_vault, "Важно/secret.md", op="overwrite", command="test")
    assert meta is None


def test_mass_delete_dry_run_does_not_delete(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(maintain_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    rel = "Wiki/_machine/drafts/tmp.md"
    assert (tmp_vault / rel).is_file()
    result = maintain_mod.run_maintain_mass_delete(
        tmp_vault,
        prefixes=["Wiki/_machine/drafts/"],
        apply=False,
    )
    assert result.get("ok")
    assert result.get("dry_run") is True
    assert rel in (result.get("would_delete") or [])
    assert (tmp_vault / rel).is_file()


def test_mass_delete_refuses_protected(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(maintain_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    result = maintain_mod.run_maintain_mass_delete(
        tmp_vault,
        prefixes=["Важно/"],
        apply=False,
    )
    assert result.get("ok")
    assert not result.get("would_delete")
    refused = result.get("refused") or []
    assert any(r.get("reason") == "protected" for r in refused) or result.get("count") == 0
    assert (tmp_vault / "Важно" / "secret.md").is_file()


def test_mass_delete_apply_snapshots(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(maintain_mod, "acquire_gpu", lambda *_a, **_k: _DummyLock())
    rel = "Wiki/_machine/drafts/tmp.md"
    result = maintain_mod.run_maintain_mass_delete(
        tmp_vault,
        prefixes=["Wiki/_machine/drafts/"],
        apply=True,
    )
    assert result.get("ok")
    assert rel in (result.get("deleted") or [])
    assert not (tmp_vault / rel).exists()
    revs = list_revisions(tmp_vault, rel=rel, limit=5)
    assert revs


def test_obsidian_put_rest_first_then_fs_fallback(tmp_vault: Path):
    from second_brain import tools as tools_mod

    rel = "Homelab/Note.md"
    rest_calls: list[str] = []

    def fake_rest(method, path, **kwargs):
        rest_calls.append(f"{method}:{path}")
        return 204, "ok"

    with patch.object(tools_mod, "obsidian_request", fake_rest):
        with patch.object(tools_mod, "_best_effort_vault_rag_upsert", lambda *_a, **_k: None):
            out = tools_mod.tool_obsidian_put(rel, "# Note\n\nvia rest\n")
    assert "204" in out
    assert "fs-fallback" not in out
    assert rest_calls and rest_calls[0].startswith("PUT:")

    def boom(*_a, **_k):
        raise RuntimeError("obsidian offline")

    with patch.object(tools_mod, "obsidian_request", boom):
        with patch.object(tools_mod, "_best_effort_vault_rag_upsert", lambda *_a, **_k: None):
            out2 = tools_mod.tool_obsidian_put(rel, "# Note\n\nvia fs\n")
    assert "fs-fallback" in out2
    assert "via fs" in (tmp_vault / rel).read_text(encoding="utf-8")
    revs = list_revisions(tmp_vault, rel=rel, limit=5)
    assert revs


def test_obsidian_patch_and_delete_fs_fallback(tmp_vault: Path):
    from second_brain import tools as tools_mod

    rel = "Homelab/Note.md"
    (tmp_vault / rel).write_text("# Note\n\n## Section\nold\n", encoding="utf-8")

    def boom(*_a, **_k):
        raise RuntimeError("offline")

    with patch.object(tools_mod, "obsidian_request", boom):
        with patch.object(tools_mod, "_best_effort_vault_rag_upsert", lambda *_a, **_k: None):
            patched = tools_mod.tool_obsidian_patch(
                rel,
                operation="append",
                target_type="heading",
                target="Section",
                content="new line\n",
            )
    assert "fs-fallback" in patched
    body = (tmp_vault / rel).read_text(encoding="utf-8")
    assert "new line" in body

    draft = "Wiki/_machine/drafts/tmp.md"
    (tmp_vault / draft).write_text("# doomed\n", encoding="utf-8")
    with patch.object(tools_mod, "obsidian_request", boom):
        deleted = tools_mod.tool_vault_delete_safe(draft)
    assert "fs-fallback" in deleted or "deleted" in deleted
    assert not (tmp_vault / draft).exists()
    assert list_revisions(tmp_vault, rel=draft, limit=3)


def test_write_file_vault_path_routes_through_obsidian_put(tmp_vault: Path):
    from second_brain import tools as tools_mod

    seen: list[tuple[str, str]] = []

    def fake_put(path: str, content: str) -> str:
        seen.append((path, content))
        return f"wrote http=204 path={path}"

    with patch.object(tools_mod, "tool_obsidian_put", fake_put):
        out = tools_mod.tool_write_file(str(tmp_vault / "Homelab" / "Routed.md"), "# routed\n")
    assert seen
    assert seen[0][0] == "Homelab/Routed.md"
    assert "routed" in seen[0][1]
    assert "204" in out


def test_restore_revision_uses_obsidian_put(tmp_vault: Path):
    from second_brain import tools as tools_mod

    rel = "Homelab/Note.md"
    meta = snapshot_before_write(tmp_vault, rel, op="overwrite", command="test")
    assert meta
    (tmp_vault / rel).write_text("# Note\n\nchanged\n", encoding="utf-8")
    items = list_revisions(tmp_vault, rel=rel, limit=1)
    put_calls: list[str] = []

    def tracking_put(path: str, content: str) -> str:
        put_calls.append(path)
        target = tmp_vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote http=204 path={path}"

    with patch.object(tools_mod, "tool_obsidian_put", tracking_put):
        out = restore_revision(tmp_vault, rev_id=str(items[0]["id"]), apply=True)
    assert out.get("ok") and out.get("applied")
    assert put_calls == [rel]
    assert "body" in (tmp_vault / rel).read_text(encoding="utf-8")

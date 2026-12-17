from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from second_brain.obsidian_format import validate_canvas_json
from second_brain.pipelines import family_review as fr
from second_brain.revisions import list_revisions
from second_brain.safety import assert_family_note_rel


@pytest.fixture
def tmp_vault(tmp_path: Path, monkeypatch) -> Path:
    vault = tmp_path / "vault"
    (vault / "Startups").mkdir(parents=True)
    (vault / "Pet-Projects").mkdir(parents=True)
    (vault / "Raw" / "_machine").mkdir(parents=True)
    (vault / "Wiki" / "_machine").mkdir(parents=True)
    (vault / "Startups" / "_HOME.md").write_text(
        "---\ntitle: \"Startups\"\ntype: hub\n---\n\n# Startups\n\n",
        encoding="utf-8",
    )
    (vault / "Startups" / "MyStartup.md").write_text(
        "---\ntitle: \"MyStartup\"\nfamily: \"Startups\"\ntype: thought\n---\n\n"
        "# MyStartup\n\nPersonal product notes.\n\nSee [[Startups/_HOME]]\n",
        encoding="utf-8",
    )
    (vault / "Startups" / "AcmeCorp.md").write_text(
        "---\ntitle: \"AcmeCorp\"\nfamily: \"Startups\"\ntype: thought\n---\n\n"
        "# AcmeCorp\n\nCompany overview linked from [[Startups/MyStartup]].\n",
        encoding="utf-8",
    )
    (vault / "Startups" / "Stub.md").write_text("# Stub\n\nshort\n", encoding="utf-8")
    (vault / "Pet-Projects" / "_HOME.md").write_text("# Pet-Projects\n", encoding="utf-8")
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(vault))
    monkeypatch.setenv("LOCAL_MINI_ROOTS", str(vault))
    return vault


def test_assert_family_note_rel(tmp_vault: Path):
    assert assert_family_note_rel("Startups/MyStartup.md") == "Startups/MyStartup.md"
    with pytest.raises(PermissionError):
        assert_family_note_rel("Startups/_HOME.md")
    with pytest.raises(PermissionError):
        assert_family_note_rel("Wiki/Terms/X.md")


def test_move_and_relink(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(fr, "acquire_gpu", lambda *_a, **_k: _DummyLock())

    def fake_put(path: str, content: str) -> str:
        target = tmp_vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote http=204 path={path}"

    with patch("second_brain.pipelines.family_review.tool_obsidian_put", fake_put):
        with patch("second_brain.tools.tool_obsidian_put", fake_put):
            out = fr.move_vault_note(
                tmp_vault,
                "Startups/MyStartup.md",
                "Pet-Projects",
                dry_run=False,
                reason="personal project",
            )
    assert out.get("ok")
    assert out.get("moved") is True
    assert out["dest"] == "Pet-Projects/MyStartup.md"
    assert (tmp_vault / "Pet-Projects" / "MyStartup.md").is_file()
    assert not (tmp_vault / "Startups" / "MyStartup.md").exists()
    acme = (tmp_vault / "Startups" / "AcmeCorp.md").read_text(encoding="utf-8")
    assert "[[Pet-Projects/MyStartup]]" in acme
    revs = list_revisions(tmp_vault, rel="Startups/MyStartup.md", limit=3)
    assert revs


def test_detect_heal_candidates(tmp_vault: Path):
    cands = fr.detect_heal_candidates(tmp_vault, families=["Startups"], max_notes=10)
    rels = {c["rel"] for c in cands}
    assert "Startups/Stub.md" in rels


def test_heal_heuristic_fallback(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(fr, "acquire_gpu", lambda *_a, **_k: _DummyLock())

    def fake_put(path: str, content: str) -> str:
        (tmp_vault / path).write_text(content, encoding="utf-8")
        return f"wrote http=204 path={path}"

    def boom(*_a, **_k):
        raise RuntimeError("no llm")

    with patch("second_brain.pipelines.family_review.tool_obsidian_put", fake_put):
        with patch("second_brain.pipelines.family_review.run_agent_loop", boom):
            out = fr.heal_family_note(tmp_vault, "Startups/Stub.md", dry_run=False)
    assert out.get("healed") is True
    body = (tmp_vault / "Startups" / "Stub.md").read_text(encoding="utf-8")
    assert body.startswith("---")
    assert "family:" in body
    assert "[[Startups/_HOME]]" in body
    assert list_revisions(tmp_vault, rel="Startups/Stub.md", limit=1)


def test_family_canvas_normalize_and_write(tmp_vault: Path):
    raw = {
        "nodes": [
            {"id": "home", "type": "file", "file": "Startups/_HOME.md", "x": 0, "y": 0, "width": 400, "height": 160},
            {"id": "n1", "type": "file", "file": "Startups/AcmeCorp.md", "x": 0, "y": 200, "width": 400, "height": 120},
        ],
        "edges": [{"id": "e1", "fromNode": "home", "toNode": "n1"}],
    }
    normalized = fr.normalize_canvas_ids(raw, family="Startups")
    problems = validate_canvas_json(normalized)
    assert problems == []

    def fake_put(path: str, content: str) -> str:
        target = tmp_vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote http=204 path={path}"

    with patch("second_brain.pipelines.family_review.tool_obsidian_put", fake_put):
        out = fr.write_family_canvas(tmp_vault, "Startups", normalized, dry_run=False)
    assert out.get("written") is True
    canvas_path = tmp_vault / "Startups" / "_Map.canvas"
    assert canvas_path.is_file()
    data = json.loads(canvas_path.read_text(encoding="utf-8"))
    assert validate_canvas_json(data) == []
    home = (tmp_vault / "Startups" / "_HOME.md").read_text(encoding="utf-8")
    assert "[[Startups/_Map.canvas]]" in home


def test_run_family_review_heuristic(tmp_vault: Path, monkeypatch):
    class _DummyLock:
        def release(self) -> None:
            return None

    monkeypatch.setattr(fr, "acquire_gpu", lambda *_a, **_k: _DummyLock())

    def fake_put(path: str, content: str) -> str:
        target = tmp_vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote http=204 path={path}"

    with patch("second_brain.pipelines.family_review.tool_obsidian_put", fake_put):
        with patch("second_brain.pipelines.family_review.run_agent_loop", side_effect=RuntimeError("skip")):
            with patch("second_brain.pipelines.hubs.run_hubs_update", return_value={"ok": True}):
                out = fr.run_family_review(
                    tmp_vault,
                    family="Startups",
                    dry_run=False,
                    skip_triage_llm=True,
                    max_heals=5,
                    max_moves=5,
                )
    assert out.get("ok")
    assert (tmp_vault / "Raw" / "_machine" / "family-review-state.json").is_file()

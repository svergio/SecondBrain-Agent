"""Hybrid Wiki + RAG nav: TOC, vault_links, incremental patch, embedded FM strip."""

from __future__ import annotations

from pathlib import Path


def test_strip_frontmatter_removes_embedded_yaml_after_h1() -> None:
    from second_brain.obsidian_format import ensure_frontmatter, strip_frontmatter

    raw = """# Kata Containers

---
title: Kata Containers
type: technology
tags:
  - technology
aliases:
  - Kata
---

# Kata Containers

## Что это

Kata is a secure container runtime.
"""
    body = strip_frontmatter(raw)
    assert body.startswith("# Kata Containers")
    assert "type: technology" not in body
    assert body.count("# Kata Containers") == 1
    cleaned = ensure_frontmatter(
        body,
        title="Kata Containers",
        family="Wiki",
        note_type="wiki-technology",
        tags=["wiki"],
    )
    assert cleaned.startswith("---\n")
    assert cleaned.count("# Kata Containers") == 1
    assert "---\ntitle: Kata Containers\ntype:" not in cleaned


def test_write_wiki_home_groups_written_pages(tmp_path: Path) -> None:
    from second_brain.pipelines import wiki as w

    vault = Path(tmp_path)
    page = vault / "Wiki" / "Technologies" / "Kata Containers.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        "---\ntitle: Kata\nsources:\n  - \"[[Homelab/Note]]\"\n---\n\n"
        "# Kata Containers\n\n## Что это\n\n"
        "Kata Containers is a secure VM-based runtime. More text here.\n\n"
        "## Источники\n\n### Vault\n- [[Homelab/Note]]\n",
        encoding="utf-8",
    )
    state = {
        "version": 1,
        "items": {
            "kata containers": {
                "name": "Kata Containers",
                "status": "written",
                "kind": "technology",
                "domain_hint": "Kubernetes",
                "page_path": "Wiki/Technologies/Kata Containers.md",
                "source_paths": ["Homelab/Note.md"],
                "why_seen": "sandboxing",
            }
        },
        "stats": {"written": 1},
        "updated_at": "2026-12-16T00:00:00+00:00",
    }
    home = w.write_wiki_home(vault, state)
    text = home.read_text(encoding="utf-8")
    assert home.name == "_HOME.md"
    assert "## Technologies" in text
    assert "### Kubernetes" in text
    assert "[[Wiki/Technologies/Kata Containers|Kata Containers]]" in text
    assert "secure VM-based runtime" in text
    assert "sources: 1" in text


def test_tool_wiki_toc_and_vault_links(tmp_path: Path, monkeypatch) -> None:
    from second_brain import tools as t
    from second_brain.pipelines import wiki as w

    vault = Path(tmp_path)
    monkeypatch.setattr(t.config, "vault_root", lambda: vault)

    fam = vault / "Homelab" / "Sandbox.md"
    fam.parent.mkdir(parents=True)
    fam.write_text(
        "---\ntitle: Sandbox\nsources:\n  - \"[[Экспорты чатов/kata.md]]\"\n---\n\n"
        "# Sandbox\n\nSee [[Wiki/Technologies/Kata Containers|Kata]].\n",
        encoding="utf-8",
    )
    (vault / "Экспорты чатов").mkdir(parents=True)
    (vault / "Экспорты чатов" / "kata.md").write_text("# export\n", encoding="utf-8")

    wiki_page = vault / "Wiki" / "Technologies" / "Kata Containers.md"
    wiki_page.parent.mkdir(parents=True)
    wiki_page.write_text(
        "---\ntitle: Kata\naliases:\n  - Kata\nsources:\n  - \"[[Homelab/Sandbox]]\"\n---\n\n"
        "# Kata Containers\n\n## Что это\n\nKata is VM isolation.\n\n"
        "## Связанные заметки\n\n- [[Wiki/Technologies/gVisor|gVisor]]\n\n"
        "## Источники\n\n### Vault\n- [[Homelab/Sandbox]]\n",
        encoding="utf-8",
    )
    (vault / "Wiki" / "Technologies" / "gVisor.md").write_text(
        "# gVisor\n\nUserspace sandbox.\n", encoding="utf-8"
    )

    state = {
        "version": 1,
        "items": {
            "kata containers": {
                "name": "Kata Containers",
                "status": "written",
                "kind": "technology",
                "page_path": "Wiki/Technologies/Kata Containers.md",
                "source_paths": ["Homelab/Sandbox.md"],
            }
        },
        "stats": {"written": 1},
        "updated_at": "2026-12-16T00:00:00+00:00",
    }
    w.save_state(vault, state)
    w.write_wiki_home(vault, state)

    toc = t.tool_wiki_toc(query="Kata", kind="technology")
    assert "Kata Containers" in toc

    links = t.tool_vault_links("Wiki/Technologies/Kata Containers.md")
    assert "Homelab/Sandbox.md" in links
    assert "Wiki/Technologies/gVisor.md" in links
    assert "Экспорты чатов/kata.md" in links
    assert "Homelab/Sandbox.md" in links  # backlink from family note


def test_incremental_update_wiki_from_note_idempotent(tmp_path: Path, monkeypatch) -> None:
    from second_brain.pipelines import wiki as w
    from second_brain.pipelines import wiki_link as wl

    vault = Path(tmp_path)
    wiki_page = vault / "Wiki" / "Technologies" / "HAMi.md"
    wiki_page.parent.mkdir(parents=True)
    wiki_page.write_text(
        "---\ntitle: HAMi\nsources:\n  - \"[[AI-Агенты-и-MCP/Old]]\"\n---\n\n"
        "# HAMi\n\n## Что это\n\nGPU sharing.\n\n"
        "## Зачем встречается во втором мозге\n\n"
        "- old context\n\n"
        "## Источники\n\n### Vault\n- [[AI-Агенты-и-MCP/Old]]\n",
        encoding="utf-8",
    )
    state = {
        "version": 1,
        "items": {
            "hami": {
                "name": "HAMi",
                "status": "written",
                "kind": "technology",
                "page_path": "Wiki/Technologies/HAMi.md",
                "source_paths": ["AI-Агенты-и-MCP/Old.md"],
            }
        },
        "stats": {"written": 1},
    }
    w.save_state(vault, state)

    puts: list[tuple[str, str]] = []

    def fake_put(path: str, content: str) -> str:
        puts.append((path, content))
        (vault / path).write_text(content, encoding="utf-8")
        return "http=200\nok"

    monkeypatch.setattr(wl, "tool_obsidian_put", fake_put)

    note_rel = "AI-Агенты-и-MCP/New GPU note.md"
    note_body = (
        "# New GPU note\n\n"
        "We use HAMi for MIG-style sharing in the cluster.\n\n"
        "See [[Wiki/Technologies/HAMi|HAMi]].\n"
    )
    out1 = wl.incremental_update_wiki_from_note(vault, note_rel, note_body)
    assert out1["ok"] is True
    assert "Wiki/Technologies/HAMi.md" in out1["updated"]
    body1 = wiki_page.read_text(encoding="utf-8")
    assert "New GPU note" in body1
    assert "### Vault" in body1
    assert "Из [[AI-Агенты-и-MCP/New GPU note]]" in body1

    out2 = wl.incremental_update_wiki_from_note(vault, note_rel, note_body)
    assert out2["ok"] is True
    # second pass should not rewrite again
    assert out2["updated"] == []
    body2 = wiki_page.read_text(encoding="utf-8")
    assert body2.count("New GPU note") == body1.count("New GPU note")
    st = w.load_state(vault)
    assert note_rel in (st["items"]["hami"].get("source_paths") or [])
    assert (vault / "Wiki" / "_HOME.md").is_file()

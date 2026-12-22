from __future__ import annotations

from pathlib import Path

import pytest

from second_brain.pipelines import curation as cur
from second_brain.pipelines.hybrid_orchestrate import _snapshot_has_work
from second_brain.pipelines.orchestrate import status_snapshot
from second_brain.pipelines.thought import delete_raw_source, iter_raw_chat_files
from second_brain.obsidian_format import drop_repeated_list_items, keep_last_document
from second_brain.thought_schema import is_junk_wiki_link, verify_thought_markdown
from second_brain.tools import tool_vault_delete_safe


DOC = (
    "# Kafka retention\n\n"
    "Broker keeps segments for 7 days.\n\n"
    "```md\n# not a chat heading\nuser: this fence is documentation\n```\n"
    + ("padding line for excerpt cap.\n" * 80)
    + "TAIL_MARKER_NOT_IN_WRITE_PROMPT\n"
)

REF_CARD = (
    "---\ntitle: Kafka docs\n---\n\n# Kafka docs\n\n"
    "## Суть\nДокументация описывает хранение сегментов брокера и срок retention.\n\n"
    "## Содержание\nСтраница задаёт retention 7 дней и правило удаления старых сегментов.\n\n"
    "## Применение\nНа кластере выставляют log.retention.hours и проверяют размер каталога логов.\n\n"
    "## Источники\n### Заметки\n- [[Library/docs/homelab/kafka]]\n### Web\n- нет проверенного URL\n"
)


@pytest.fixture()
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(tmp_path))
    (tmp_path / "Raw" / "docs" / "homelab").mkdir(parents=True)
    (tmp_path / "Raw" / "books" / "ops").mkdir(parents=True)
    (tmp_path / "Homelab").mkdir()
    (tmp_path / "Raw" / "docs" / "homelab" / "kafka.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "Raw" / "chat.md").write_text("user: ping\nassistant: pong about kafka\n", encoding="utf-8")
    return tmp_path


def test_nested_docs_are_curation_candidates_after_flat_chats(vault: Path) -> None:
    rels = [p.relative_to(vault).as_posix() for p in cur.iter_curation_candidates(vault, max_files=20)]
    assert "Raw/chat.md" in rels
    assert "Raw/docs/homelab/kafka.md" in rels
    assert rels.index("Raw/chat.md") < rels.index("Raw/docs/homelab/kafka.md")


def test_catalog_includes_nested_reference_pages(vault: Path) -> None:
    rows = cur.build_or_update_raw_catalog(vault, force=True)
    rels = {str(r.get("rel")) for r in rows}
    assert "Raw/docs/homelab/kafka.md" in rels
    doc = next(r for r in rows if r["rel"] == "Raw/docs/homelab/kafka.md")
    assert doc.get("kind") == "reference"
    assert "user:" not in str(doc.get("user_preview") or "")


def test_reference_source_moves_to_library_instead_of_delete(vault: Path) -> None:
    rel = "Raw/docs/homelab/kafka.md"
    assert delete_raw_source(vault, rel) is True
    assert not (vault / rel).exists()
    moved = vault / "Library" / "docs" / "homelab" / "kafka.md"
    assert moved.is_file()
    assert "7 days" in moved.read_text(encoding="utf-8")


def test_chat_source_is_still_deleted(vault: Path) -> None:
    assert delete_raw_source(vault, "Raw/chat.md") is True
    assert not (vault / "Raw" / "chat.md").exists()
    assert not (vault / "Library").exists()


def test_noise_delete_refuses_reference_pages(vault: Path) -> None:
    with pytest.raises(PermissionError):
        tool_vault_delete_safe("Raw/docs/homelab/kafka.md")
    assert (vault / "Raw" / "docs" / "homelab" / "kafka.md").is_file()


def test_thought_batch_skips_reference_pages(vault: Path) -> None:
    rels = [p.relative_to(vault).as_posix() for p in iter_raw_chat_files(vault)]
    assert "Raw/chat.md" in rels
    assert "Raw/docs/homelab/kafka.md" not in rels


def test_library_wikilink_is_not_junk() -> None:
    assert is_junk_wiki_link("Library/docs/homelab/kafka") is False
    assert is_junk_wiki_link("Raw/docs/homelab/kafka") is True


def test_reference_card_uses_reference_headings() -> None:
    problems = verify_thought_markdown(
        REF_CARD,
        code_blocks=[],
        allowed_urls=[],
        required_links=[],
        kind="reference",
    )
    assert problems == []
    chat_problems = verify_thought_markdown(
        REF_CARD,
        code_blocks=[],
        allowed_urls=[],
        required_links=[],
    )
    assert any(p.startswith("missing:## Задача") for p in chat_problems)


def test_card_glued_from_two_documents_fails_verify() -> None:
    body = REF_CARD.split("---\n", 2)[2]
    glued = REF_CARD.rstrip() + "---\ntitle: Kafka docs\n---\n" + body + "\n```bash\n# Kafka docs\n```\n"
    problems = verify_thought_markdown(glued, code_blocks=[], allowed_urls=[], required_links=[], kind="reference")
    assert "duplicate_document" in problems
    fenced_only = REF_CARD + "\n```bash\n# Kafka docs\n```\n"
    assert verify_thought_markdown(fenced_only, code_blocks=[], allowed_urls=[], required_links=[], kind="reference") == []
    kept = keep_last_document("Preamble.\n\n" + glued.replace("## Суть\n", "## Draft\n", 1))
    assert kept.count("title:") == 0 and "## Draft" not in kept
    kept = keep_last_document(glued)
    assert kept.startswith("---\ntitle: Kafka docs\n---\n") and kept.count("title:") == 1
    assert verify_thought_markdown(kept, code_blocks=[], allowed_urls=[], required_links=[], kind="reference") == []


def test_hybrid_sees_nested_docs_as_remaining_work(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (vault / "Raw" / "chat.md").unlink()
    snap = status_snapshot(vault)
    assert int(snap.get("raw_remaining_refs") or 0) == 1
    assert _snapshot_has_work({**snap, "wiki_stats": {}, "distill_backlog": 0, "promote_queued": 0})


def test_write_prompt_sends_docs_to_scan_docs(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def loop(task: str, **kw: object) -> dict[str, object]:
        seen["task"] = task
        return {"ok": True, "answer": REF_CARD, "steps": 1}

    monkeypatch.setattr(cur, "run_agent_loop", loop)
    monkeypatch.setattr(cur, "tool_obsidian_put", lambda path, content: "wrote http=204")
    monkeypatch.setattr(cur, "_oneshot_text", lambda **kw: REF_CARD)
    res = cur.synthesize_curated_note(
        vault,
        {
            "title": "Kafka docs",
            "family": "Homelab",
            "dest_rel": "Homelab/Kafka docs.md",
            "rels": ["Raw/docs/homelab/kafka.md"],
            "recommended_max_tokens": 2000,
        },
        writer_model="qwen-test",
    )
    assert "scan_docs" in seen["task"]
    assert DOC not in seen["task"]
    assert res["ok"] is True
    assert (vault / "Library" / "docs" / "homelab" / "kafka.md").is_file()
    assert not (vault / "Raw" / "docs" / "homelab" / "kafka.md").exists()


def test_looping_link_list_collapses_to_one_copy() -> None:
    links = "- [Legion Rollable](https://example.com/a)\n- [ThinkBook Gen 3](https://example.com/b)\n"
    code = "```bash\n- [Legion Rollable](https://example.com/a)\n```\n"
    text = "# Laptops\n\n### Web\n\n" + links * 13 + code + "- ok\n- ok\n"
    out = drop_repeated_list_items(text)
    assert out.count("example.com/a") == 2 and out.count("example.com/b") == 1
    assert out.endswith(code + "- ok\n- ok\n")


def test_update_does_not_carry_over_a_broken_previous_version(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    junk = "Готов записать заметку одним проходом, как только инструменты снова станут доступны."
    (vault / "Homelab" / "Kafka docs.md").write_text(
        f"---\ntitle: Kafka docs\n---\n\n# Kafka docs\n\n## Summary of work done so far\n\n{junk}\n\n## Суть\n\n"
        "(черновик секции — заполнить содержанием из исходного Raw.)\n",
        encoding="utf-8",
    )
    written: dict[str, str] = {}
    monkeypatch.setattr(cur, "run_agent_loop", lambda task, **kw: {"ok": True, "answer": REF_CARD, "steps": 1})
    monkeypatch.setattr(cur, "tool_obsidian_put", lambda path, content: written.setdefault("text", content) and "wrote http=204")
    monkeypatch.setattr(cur, "_oneshot_text", lambda **kw: REF_CARD)
    res = cur.synthesize_curated_note(
        vault,
        {
            "title": "Kafka docs",
            "family": "Homelab",
            "dest_rel": "Homelab/Kafka docs.md",
            "rels": ["Raw/docs/homelab/kafka.md"],
            "recommended_max_tokens": 2000,
        },
        writer_model="qwen-test",
    )
    assert res["ok"] is True
    assert junk not in written["text"]
    assert "черновик секции" not in written["text"]


def test_decide_does_not_mark_reference_as_noise(vault: Path) -> None:
    delete_map = cur.noise_delete_map(
        [
            {
                "rel": "Raw/docs/homelab/kafka.md",
                "is_smoke_hint": True,
                "decision_action_hint": "delete_noise",
            },
            {
                "rel": "Raw/chat.md",
                "is_smoke_hint": False,
                "decision_action_hint": "delete_noise",
            },
        ],
        plan_delete=[],
    )
    assert "Raw/docs/homelab/kafka.md" not in delete_map
    assert delete_map["Raw/chat.md"] == "decision_delete_noise"


def test_reference_group_splits_by_folder_cap(vault: Path) -> None:
    rels = [f"Raw/docs/homelab/p{i}.md" for i in range(8)]
    groups = cur.cap_reference_groups([{"rels": rels, "title": "Homelab docs"}])
    assert [len(g["rels"]) for g in groups] == [6, 2]


def test_reference_pages_skipped_by_decide_still_get_a_card(vault: Path) -> None:
    summaries = [
        {"rel": "Raw/chat.md", "kind": "chat", "title": "ping"},
        {"rel": "Raw/docs/tools/pdf.md", "kind": "reference", "title": "pdf-inspector", "decision_family_hint": "Work-Dev"},
        {"rel": "Raw/docs/tools/ocr.md", "kind": "reference", "title": "OCR runtime"},
        {"rel": "Raw/books/ops/sre.md", "kind": "reference", "title": "SRE book", "decision_family_hint": "nonsense"},
        {"rel": "Raw/docs/homelab/kafka.md", "kind": "reference", "title": "Kafka"},
    ]
    planned = [{"title": "Kafka docs", "family": "Homelab", "rels": ["Raw/docs/homelab/kafka.md"], "kind": "single"}]

    tasks = cur.reference_write_tasks(summaries, planned, families=["Homelab", "Work-Dev", "new-ru-tech"])

    by_rels = {tuple(t["rels"]): t for t in tasks}
    assert set(by_rels) == {("Raw/docs/tools/pdf.md", "Raw/docs/tools/ocr.md"), ("Raw/books/ops/sre.md",)}
    assert by_rels[("Raw/docs/tools/pdf.md", "Raw/docs/tools/ocr.md")]["family"] == "Work-Dev"
    assert by_rels[("Raw/books/ops/sre.md",)]["family"] == "new-ru-tech"
    assert by_rels[("Raw/books/ops/sre.md",)]["title"] == "SRE book"

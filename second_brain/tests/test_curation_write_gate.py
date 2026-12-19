from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pytest

STATUS_REPORT = (
    "# Grok Bot\n\n## Статус: лимит шагов достигнут — итоговая заметка ещё не записана\n\n"
    "Сделано: vault_grep по chat-export.\n\n"
    "Продолжите запрос, и я верну готовую заметку одним сообщением без tool-вызовов.\n"
)

FULL_NOTE = (
    "# Test\n\n> [!abstract]\n> Короткая выжимка заметки для проверки.\n\n"
    "## Задача\nПонять, как подключить диск к iMac 2017 и что выбрать вместо Target Display.\n"
    "## Вывод\nБерём SSD 2,5 дюйма с адаптером и датчиком температуры OWC, экран не используем.\n"
    "## Разбор\nTarget Display Mode на iMac 2017 недоступен, остаются Luna Display и VNC.\n"
    "## Ход\nСначала искали адаптер, потом сравнивали варианты вывода картинки на iMac.\n"
    "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
)


def test_scaffolded_status_report_fails_verify() -> None:
    from second_brain.thought_schema import ensure_thought_scaffold, verify_thought_markdown

    draft = ensure_thought_scaffold(STATUS_REPORT, title="Grok Bot")
    problems = verify_thought_markdown(draft, code_blocks=[], allowed_urls=[], required_links=[])
    assert "agent_status_report" in problems
    assert any(p.startswith("placeholder_sections:") for p in problems)


def test_full_note_passes_verify() -> None:
    from second_brain.thought_schema import verify_thought_markdown

    problems = verify_thought_markdown(
        FULL_NOTE, code_blocks=[], allowed_urls=["https://example.com"], required_links=[]
    )
    assert problems == []


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    (tmp_path / "Raw").mkdir()
    (tmp_path / "Homelab").mkdir()
    (tmp_path / "Raw" / "src.md").write_text(
        "user: hello\nassistant: world https://example.com\n", encoding="utf-8"
    )
    return tmp_path


def _synthesize(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    loop_answer: str,
    oneshot: str,
    loop: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from second_brain.pipelines import curation as cur

    oneshot_calls: list[str] = []

    def fake_oneshot(**kwargs: Any) -> str:
        oneshot_calls.append(kwargs.get("phase") or "")
        return oneshot

    monkeypatch.setattr(
        cur, "run_agent_loop", loop or (lambda task, **kw: {"ok": True, "answer": loop_answer, "steps": 6})
    )
    monkeypatch.setattr(cur, "_oneshot_text", fake_oneshot)
    monkeypatch.setattr(cur, "repair_missing_sections", lambda vault, draft, *a, **k: draft)
    monkeypatch.setattr(cur, "tool_obsidian_put", lambda path, content: f"wrote http=204 path={path}")
    res = cur.synthesize_curated_note(
        vault,
        {
            "title": "Test",
            "family": "Homelab",
            "dest_rel": "Homelab/Test.md",
            "rels": ["Raw/src.md"],
            "related": [],
            "required_links": [],
            "tags": [],
            "recommended_max_tokens": 1200,
        },
        writer_model="qwen4-35b-iq2",
    )
    res["_oneshot_calls"] = oneshot_calls
    return res


def test_status_report_never_deletes_raw(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = _synthesize(vault, monkeypatch, STATUS_REPORT, STATUS_REPORT)
    assert res["ok"] is False
    assert (vault / "Raw" / "src.md").is_file()


def test_rejected_agent_draft_falls_back_to_oneshot(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = _synthesize(vault, monkeypatch, STATUS_REPORT, FULL_NOTE)
    assert res["_oneshot_calls"] == ["curate-write"]
    assert res["ok"] is True
    assert not (vault / "Raw" / "src.md").exists()


def test_deleted_raw_has_revision_snapshot(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.revisions import list_revisions

    res = _synthesize(vault, monkeypatch, FULL_NOTE, FULL_NOTE)
    assert res["ok"] is True
    assert not (vault / "Raw" / "src.md").exists()
    revs = list_revisions(vault, rel="Raw/src.md", limit=5)
    assert revs and revs[0]["op"] == "delete"


def test_wiki_backlink_skips_placeholder_notes(tmp_path: Path) -> None:
    from second_brain.pipelines.wiki_link import incremental_update_wiki_from_note
    from second_brain.thought_schema import ensure_thought_scaffold

    body = ensure_thought_scaffold(STATUS_REPORT, title="Grok Bot")
    res = incremental_update_wiki_from_note(tmp_path, "AI/Grok Bot.md", body)
    assert res["skipped"] == "draft_or_placeholder"


def test_wiki_context_drops_nested_marker_and_paths() -> None:
    from second_brain.pipelines.wiki_link import _context_snippet_for_wiki

    body = (
        "# X\n\n- `AI/Верификация ссылок.md` (методология UNKNOWN-проверки, discoverability Agentic AI)\n"
    )
    snip = _context_snippet_for_wiki(body, "Agentic AI")
    assert not snip.startswith("-")
    assert ".md`" not in snip
    assert "Agentic AI" in snip



def test_new_note_written_by_agent_tool_is_used(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def loop(task: str, **kw: Any) -> dict[str, Any]:
        (vault / "Homelab" / "Test.md").write_text(FULL_NOTE, encoding="utf-8")
        return {"ok": True, "answer": "Заметка записана.", "steps": 2}

    res = _synthesize(vault, monkeypatch, "", "", loop=loop)
    assert res["_oneshot_calls"] == []
    assert res["ok"] is True

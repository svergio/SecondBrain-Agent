from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from second_brain import config, tools
from second_brain.pipelines import curation as cur

DEST = "Homelab/Big.md"
NEW_FACT = "Новый факт из чата: узел node999 переведен на 2.5GbE и держит 4096 подключений."


def _fact(i: int) -> str:
    return f"- Узел node{i} держит {i * 7} подключений, логи пишет в каталог n{i} и ротирует их раз в {i} дней."


def _card(sections: int) -> str:
    parts = [
        '---\ntitle: "Big"\n---\n\n# Big\n\n> [!abstract]\n> Сводка по узлам домашнего кластера.\n',
        "## Задача\nПонять, как распределить нагрузку между узлами кластера.\n",
        "## Вывод\nНагрузку держат узлы с отдельными каталогами логов и ротацией.\n",
        "## Разбор\nНиже разбор по каждому узлу.\n",
    ]
    for s in range(sections):
        parts.append(f"### Группа {s}\n" + "\n".join(_fact(s * 10 + j) for j in range(10)) + "\n")
        if s == 1:
            parts.append("```bash\n# not a heading inside code\nsystemctl restart node\n```\n")
    parts += [
        "## Ход\nСначала замерили нагрузку, потом разнесли логи по каталогам.\n",
        "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n",
    ]
    return "\n".join(parts)


@pytest.fixture()
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    monkeypatch.setattr(tools, "best_effort_vault_rag_drop", lambda rel: None)
    (tmp_path / "Raw").mkdir()
    (tmp_path / "Homelab").mkdir()
    (tmp_path / "Raw" / "src.md").write_text(
        f"user: что нового по node999?\nassistant: {NEW_FACT} https://example.com\n", encoding="utf-8"
    )
    return tmp_path


def _run(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    card: str,
    loop: Callable[..., dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    (vault / DEST).write_text(card, encoding="utf-8")
    calls: list[dict[str, Any]] = []
    puts: list[str] = []

    def fake_loop(task: str, **kw: Any) -> dict[str, Any]:
        calls.append({"user": task, **kw})
        return loop(task, **kw)

    monkeypatch.setattr(cur, "run_agent_loop", fake_loop)
    monkeypatch.setattr(cur, "_oneshot_text", lambda **kw: "DONE")
    monkeypatch.setattr(cur, "repair_missing_sections", lambda vault, draft, *a, **k: draft)
    monkeypatch.setattr(cur, "tool_obsidian_put", lambda path, content: puts.append(content) or "wrote http=204")
    res = cur.synthesize_curated_note(
        vault,
        {
            "title": "Big",
            "family": "Homelab",
            "dest_rel": DEST,
            "rels": ["Raw/src.md"],
            "related": [],
            "required_links": [],
            "tags": [],
            "recommended_max_tokens": 1200,
        },
        writer_model="qwen4-35b-iq2",
    )
    return res, calls, puts


def _patch_disk(vault: Path, edit: Callable[[str], str]) -> None:
    path = vault / DEST
    path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")
    later = time.time() + 5
    os.utime(path, (later, later))


def test_large_card_prompt_is_an_outline(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card = _card(60)
    assert len(card) > 40_000

    _res, calls, _puts = _run(vault, monkeypatch, card, lambda task, **kw: {"ok": True, "answer": "DONE"})

    user = calls[0]["user"]
    assert len(user) < 20_000
    assert f"### Группа 30 @{card.index('### Группа 30')}" in user
    assert _fact(300) in user
    assert _fact(305) not in user
    assert "# not a heading inside code" not in user
    assert 'title: "Big"' in user
    assert calls[0]["max_tokens"] == 8192


def test_small_card_is_inlined_whole(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card = _card(5)
    assert len(card) < cur.OUTLINE_MIN_CHARS

    _res, calls, _puts = _run(vault, monkeypatch, card, lambda task, **kw: {"ok": True, "answer": "DONE"})

    assert card in calls[0]["user"]
    assert "OUTLINE" not in calls[0]["user"]


def test_outline_disk_edit_then_done_keeps_everything(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card = _card(60)

    def loop(task: str, **kw: Any) -> dict[str, Any]:
        _patch_disk(vault, lambda text: text.replace("### Группа 30\n", f"### Группа 30\n- {NEW_FACT}\n", 1))
        return {"ok": True, "answer": "DONE", "steps": 3}

    res, _calls, puts = _run(vault, monkeypatch, card, loop)

    assert res["ok"] is True
    [written] = puts
    assert NEW_FACT in written
    assert all(_fact(i) in written for i in range(600))
    assert not (vault / "Raw" / "src.md").exists()


def test_outline_full_note_rewrite_is_rejected_and_disk_restored(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _card(60)
    short = _card(2).replace("### Группа 1\n", f"### Группа 1\n- {NEW_FACT}\n", 1)

    def loop(task: str, **kw: Any) -> dict[str, Any]:
        _patch_disk(vault, lambda text: text[:5000])
        return {"ok": True, "answer": short, "steps": 4}

    res, _calls, puts = _run(vault, monkeypatch, card, loop)

    assert res["ok"] is False
    assert res["problems"] == ["outline_mode_rewrite"]
    assert (vault / DEST).read_text(encoding="utf-8") == card
    assert puts == []
    assert (vault / "Raw" / "src.md").is_file()

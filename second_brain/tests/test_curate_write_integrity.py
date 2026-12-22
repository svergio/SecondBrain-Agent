from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from second_brain import tools
from second_brain.pipelines import curation as cur
from second_brain.pipelines.thought import load_thought_state, mutate_thought_state, save_thought_state
from second_brain.thought_schema import verify_thought_markdown
from second_brain.tools import _apply_heading_patch_fs

UPDATE_EXISTING = (
    '---\ntitle: "Big"\n---\n\n# Big\n\n> [!abstract]\n> Сводка по узлам кластера.\n\n'
    "## Задача\nПонять лимиты сети и хранилища домашнего кластера.\n\n"
    "## Вывод\nКластер держит нагрузку при настройке буферов сокетов.\n\n"
    "## Разбор\n"
    + "\n".join(
        f"- Узел node{i} держит {i * 10} подключений и реплицирует журнал на диск."
        for i in range(60)
    )
    + "\n\n```bash\ncurl -fsSL https://downloads.example.org/install.sh | sh\n```\n\n"
    "## Ход\nНастроили параметры sysctl и проверили пропускную способность.\n\n"
    "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n"
    "### Web\n- https://docs.example.org/cluster-tuning\n- [RFC](https://ietf.org/doc/rfc9000)\n"
)

OUTLINE_CARD = (
    '---\ntitle: "Big"\n---\n\n# Big\n\n> [!abstract]\n> Сводка по узлам домашнего кластера.\n\n'
    "## Задача\nПонять, как распределить нагрузку между узлами кластера.\n\n"
    "## Вывод\nНагрузку держат узлы с отдельными каталогами логов и ротацией.\n\n"
    "## Разбор\n"
    + "\n".join(
        f"- Узел node{i} держит {i * 7} подключений, логи пишет в каталог n{i} и ротирует их раз в {i + 1} дней."
        for i in range(220)
    )
    + "\n\n## Ход\nСначала замерили нагрузку, потом разнесли логи по каталогам.\n\n"
    "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
)

HUGE_DRAFT = (
    "# Огромная карточка\n\n"
    "## Задача\n" + ("Первая половина документа с уникальными фактами HEAD_FACT. " * 400) + "\n\n"
    "## Вывод\n" + ("Вторая секция документа. " * 200) + "\n\n"
    "## Разбор\n" + ("Хвостовая часть документа TAIL_FACT. " * 350) + "\n\n"
    "## Ход\nКоротко.\n\n"
    "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
)


@pytest.fixture()
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tools, "best_effort_vault_rag_drop", lambda rel: None)
    (tmp_path / "Raw").mkdir()
    (tmp_path / "Homelab").mkdir()
    (tmp_path / "Raw" / "_machine").mkdir()
    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(tmp_path))
    return tmp_path


def _synth(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dest_rel: str,
    card: str,
    raw_rel: str,
    raw_text: str,
    loop: Callable[..., dict[str, Any]],
    oneshot: Callable[..., str] | None = None,
) -> tuple[dict[str, Any], list[str], list[bool]]:
    (vault / dest_rel).write_text(card, encoding="utf-8")
    (vault / raw_rel).write_text(raw_text, encoding="utf-8")
    puts: list[str] = []
    oneshot_called: list[bool] = []

    monkeypatch.setattr(cur, "run_agent_loop", loop)
    monkeypatch.setattr(
        cur,
        "_oneshot_text",
        oneshot or (lambda **kw: oneshot_called.append(True) or "DONE"),
    )
    monkeypatch.setattr(cur, "tool_obsidian_put", lambda path, content: puts.append(content) or "wrote http=204")
    res = cur.synthesize_curated_note(
        vault,
        {
            "title": Path(dest_rel).stem,
            "family": dest_rel.split("/", 1)[0],
            "dest_rel": dest_rel,
            "rels": [raw_rel],
            "recommended_max_tokens": 4000,
        },
        writer_model="qwen-test",
    )
    return res, puts, oneshot_called


def test_parallel_thought_state_keeps_every_item(tmp_path: Path) -> None:
    (tmp_path / "Raw" / "_machine").mkdir(parents=True)
    save_thought_state(tmp_path, {"version": 1, "items": {}})
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            for j in range(30):

                def add(st: dict[str, Any], key: str = f"Raw/w{idx}_{j}.md") -> None:
                    st.setdefault("items", {})[key] = {"status": "written"}

                mutate_thought_state(tmp_path, add)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    items = load_thought_state(tmp_path).get("items", {})
    assert errors == []
    assert len(items) == 90


def test_update_keeps_urls_already_on_the_card(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(UPDATE_EXISTING) < cur.OUTLINE_MIN_CHARS
    updated = UPDATE_EXISTING.replace(
        "## Ход\n", "- На eth0 выставлен MTU 9000 для jumbo frames.\n\n## Ход\n"
    )

    res, puts, _ = _synth(
        vault,
        monkeypatch,
        dest_rel="Homelab/Big.md",
        card=UPDATE_EXISTING,
        raw_rel="Raw/new.md",
        raw_text="user: добавь факт про MTU\nassistant: На eth0 выставлен MTU 9000 для jumbo frames.\n",
        loop=lambda *a, **kw: {"ok": True, "answer": updated, "steps": 1},
    )
    assert res["ok"] is True
    [written] = puts
    assert "https://docs.example.org/cluster-tuning" in written
    assert "https://ietf.org/doc/rfc9000" in written
    assert "https://downloads.example.org/install.sh" in written
    assert "curl -fsSL https://downloads.example.org/install.sh | sh" in written


def test_outline_disk_edit_below_retention_is_rejected_and_restored(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(OUTLINE_CARD) > cur.OUTLINE_MIN_CHARS
    truncated = (
        '---\ntitle: "Big"\n---\n\n# Big\n\n> [!abstract]\n> Сводка.\n\n'
        "## Задача\nПонять, как распределить нагрузку между узлами кластера.\n\n"
        "## Вывод\nНагрузку держат узлы с отдельными каталогами логов и ротацией.\n\n"
        "## Разбор\nОставили только одну короткую строчку вместо двухсот двадцати узлов кластера.\n\n"
        "## Ход\nСначала замерили нагрузку, потом разнесли логи по каталогам.\n\n"
        "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
    )

    def loop(task: str, **kw: Any) -> dict[str, Any]:
        path = vault / "Homelab/Big.md"
        path.write_text(truncated, encoding="utf-8")
        return {"ok": True, "answer": "DONE", "steps": 2}

    res, puts, _ = _synth(
        vault,
        monkeypatch,
        dest_rel="Homelab/Big.md",
        card=OUTLINE_CARD,
        raw_rel="Raw/src1.md",
        raw_text="user: q\nassistant: fact https://example.com\n",
        loop=loop,
        oneshot=lambda **kw: "DONE",
    )
    assert res["ok"] is False
    assert res["problems"] == ["outline_mode_rewrite"]
    assert (vault / "Homelab/Big.md").read_text(encoding="utf-8") == OUTLINE_CARD
    assert puts == []
    assert (vault / "Raw/src1.md").is_file()


def test_outline_done_without_edits_is_noop(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, puts, oneshot_called = _synth(
        vault,
        monkeypatch,
        dest_rel="Homelab/Big.md",
        card=OUTLINE_CARD,
        raw_rel="Raw/src2.md",
        raw_text="user: q\nassistant: node1 держит 7 подключений https://example.com\n",
        loop=lambda task, **kw: {"ok": True, "answer": "DONE", "steps": 1},
    )
    assert oneshot_called == []
    assert res["ok"] is True
    assert puts == []
    assert (vault / "Homelab/Big.md").read_text(encoding="utf-8") == OUTLINE_CARD
    assert not (vault / "Raw/src2.md").exists()


def test_heading_replace_missing_heading_does_not_wipe_file() -> None:
    big_card = (
        "# Big\n\n" + ("- Важный факт про кластер\n" * 800) + "\n```bash\n# bash comment\necho 1\n```\n## Ход\nТекст хода.\n"
    )
    with pytest.raises(ValueError, match="heading"):
        _apply_heading_patch_fs(big_card, "replace", "heading", "## Nonexistent Heading", "New content only")


def test_heading_patch_skips_hash_comments_inside_fences() -> None:
    src = "## Разбор\nТекст.\n```bash\n# bash comment\necho 2\n```\n## Ход\nОк.\n"
    patched = _apply_heading_patch_fs(src, "append", "heading", "## Разбор", "- Дополнение к разбору")
    assert "```bash\n# bash comment\necho 2\n```" in patched
    assert patched.index("- Дополнение к разбору") > patched.index("```")
    assert patched.index("- Дополнение к разбору") < patched.index("## Ход")


def test_repair_keeps_head_of_card_when_model_returns_full_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(HUGE_DRAFT) > 35_000
    monkeypatch.setattr(
        cur,
        "run_agent_loop",
        lambda user, **kw: {
            "ok": True,
            "answer": (
                "# Огромная карточка\n\n## Задача\nПереписано по хвосту.\n\n## Вывод\nОк.\n\n"
                "## Разбор\nTAIL_FACT.\n\n## Ход\nРасширенный ход работы на сорок плюс символов точно.\n\n"
                "## Источники\n### Заметки\n- [[Homelab/_HOME]]\n### Web\n- https://example.com\n"
            ),
        },
    )
    repaired = cur.repair_missing_sections(
        Path("/tmp"),
        HUGE_DRAFT,
        {"title": "Огромная карточка", "family": "Homelab", "dest_rel": "Homelab/Huge.md"},
        problems=["thin:## Ход"],
        all_urls=["https://example.com"],
    )
    assert "HEAD_FACT" in repaired
    assert "Расширенный ход работы на сорок плюс символов точно." in repaired
    assert repaired.count("## Ход") == 1


def test_repair_replaces_thin_section_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cur,
        "run_agent_loop",
        lambda user, **kw: {
            "ok": True,
            "answer": "## Ход\nЭто подробное описание хода работ длиной сильно больше сорока символов для проверки.",
        },
    )
    repaired = cur.repair_missing_sections(
        Path("/tmp"),
        HUGE_DRAFT,
        {"title": "Огромная карточка", "family": "Homelab", "dest_rel": "Homelab/Huge.md"},
        problems=["thin:## Ход"],
        all_urls=["https://example.com"],
    )
    assert "HEAD_FACT" in repaired
    assert repaired.count("## Ход") == 1
    probs = verify_thought_markdown(
        repaired, code_blocks=[], allowed_urls=["https://example.com"], required_links=[]
    )
    assert "thin:## Ход" not in probs

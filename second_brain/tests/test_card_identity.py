from __future__ import annotations

import os
from pathlib import Path

import pytest

from second_brain import card_identity, config
from second_brain.card_identity import load_cards, resolve_card


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "vault"
    monkeypatch.setattr(config, "vault_families", lambda *a, **k: ["Entertainment", "new-ru-tech", "Life"])
    monkeypatch.setattr(card_identity, "is_protected_vault_rel", lambda rel: False)
    return root


def _card(vault: Path, rel: str, title: str, sources: list[str] | None = None) -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    src = "".join(f'\n  - "[[Экспорты чатов/{s}]]"' for s in sources or [])
    path.write_text(f'---\ntitle: "{title}"\nsources:{src}\n---\n\n# {title}\n', encoding="utf-8")


def test_reworded_title_in_another_family_updates_existing_card(vault) -> None:
    _card(vault, "Entertainment/CS2- рынок скинов и доходы Valve.md", "CS2- рынок скинов и доходы Valve")
    res = resolve_card(load_cards(vault), "Рынок скинов CS2 и доходы Valve", "Рынок скинов CS2 и доходы Valve", ["Raw/x.md"])
    assert (res.action, res.rel) == ("UPDATE", "Entertainment/CS2- рынок скинов и доходы Valve.md")


def test_titles_differing_by_short_country_code_stay_separate(vault) -> None:
    _card(vault, "Life/staging-остаться-в-КЗ.md", "staging-остаться-в-КЗ")
    res = resolve_card(load_cards(vault), "staging-остаться-в-РБ", "staging-остаться-в-РБ", ["Raw/y.md"])
    assert res.action == "ADD"


def test_partial_overlap_and_source_link_aliases_do_not_match(vault) -> None:
    path = vault / "Life/DWH и потоковая обработка.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        '---\ntitle: "DWH и потоковая обработка"\naliases:\n'
        '  - "[[Экспорты чатов/grok-Arenadata_QM_чтение_1С_шины_по_JDBC]]"\n'
        '  - "Self-hosted CRM/LMS подбор"\n---\n',
        encoding="utf-8",
    )
    cards = load_cards(vault)
    for title in ("Arenadata QM- чтение 1С шины по JDBC", "Self-hosted VPN и CRM"):
        assert resolve_card(cards, title, title, ["Raw/a.md"]).action == "ADD"


def test_sources_already_merged_is_noop(vault) -> None:
    _card(vault, "new-ru-tech/Docker сеть.md", "Docker сеть", sources=["chat-a.md", "chat-b.md"])
    res = resolve_card(load_cards(vault), "Docker сеть", "Docker сеть", ["Raw/chat-a.md"])
    assert (res.action, res.rel) == ("NOOP", "new-ru-tech/Docker сеть.md")


def test_source_already_cited_wins_over_unrelated_title(vault) -> None:
    _card(vault, "new-ru-tech/iMac 2017- адаптеры жёсткого диска.md", "iMac 2017: адаптеры жёсткого диска", sources=["grok-Hard_Drive_Adapter_for_iMac"])
    cards = load_cards(vault)
    res = resolve_card(cards, "Hard Drive Adapter для iMac", "Hard Drive Adapter для iMac", ["Raw/grok-Hard_Drive_Adapter_for_iMac.md"])
    assert (res.action, res.rel) == ("NOOP", "new-ru-tech/iMac 2017- адаптеры жёсткого диска.md")
    res = resolve_card(cards, "Hard Drive Adapter для iMac", "x", ["Raw/grok-Hard_Drive_Adapter_for_iMac.md", "Raw/grok-new.md"])
    assert (res.action, res.rel) == ("UPDATE", "new-ru-tech/iMac 2017- адаптеры жёсткого диска.md")


def test_reference_pages_with_same_file_name_are_different_sources(vault) -> None:
    path = vault / "new-ru-tech/pdf-inspector.md"
    path.parent.mkdir(parents=True)
    path.write_text('---\ntitle: "pdf-inspector"\nsources:\n  - "[[Library/docs/pdf-inspector/README]]"\n---\n', encoding="utf-8")
    cards = load_cards(vault)
    assert resolve_card(cards, "Kafka", "Kafka", ["Raw/docs/kafka/README.md"]).action == "ADD"
    res = resolve_card(cards, "PDF OCR", "PDF OCR", ["Raw/docs/pdf-inspector/README.md"])
    assert (res.action, res.rel) == ("NOOP", "new-ru-tech/pdf-inspector.md")


def test_stage_prep_merges_tasks_into_one_existing_card_and_drops_noop_raws(vault, monkeypatch) -> None:
    from second_brain.pipelines import curation

    _card(vault, "Entertainment/CS2- рынок скинов и доходы Valve.md", "CS2- рынок скинов и доходы Valve")
    _card(vault, "new-ru-tech/Docker сеть.md", "Docker сеть", sources=["chat-c.md"])
    for name in ("chat-a.md", "chat-b.md", "chat-c.md"):
        (vault / "Raw").mkdir(exist_ok=True)
        (vault / "Raw" / name).write_text("text", encoding="utf-8")
    raw_c, card = vault / "Raw/chat-c.md", vault / "new-ru-tech/Docker сеть.md"
    os.utime(raw_c, (card.stat().st_mtime - 60,) * 2)
    deleted: list[str] = []
    monkeypatch.setattr(curation, "delete_raw_source", lambda v, rel: deleted.append(rel) or True)
    monkeypatch.setattr(curation, "research_related", lambda *a, **k: ([], []))
    monkeypatch.setattr(curation, "decide_token_budget_with_inkling", lambda *a, **k: {"recommended_max_tokens": 1000})

    out = curation.execute_inkling_stage_prep(
        vault,
        delete_items=[],
        write_tasks=[
            {"title": "Рынок скинов CS2 и доходы Valve", "family": "Entertainment", "rels": ["Raw/chat-a.md"]},
            {"title": "CS2- рынок скинов и доходы Valve", "family": "Life", "rels": ["Raw/chat-b.md"]},
            {"title": "Docker сеть", "family": "new-ru-tech", "rels": ["Raw/chat-c.md"]},
        ],
    )

    assert deleted == ["Raw/chat-c.md"] == out["noop_rels"]
    [task] = out["tasks"]
    assert task["dest_rel"] == "Entertainment/CS2- рынок скинов и доходы Valve.md"
    assert task["rels"] == ["Raw/chat-a.md", "Raw/chat-b.md"]
    assert task["aliases"] == ["Рынок скинов CS2 и доходы Valve"]
    assert task["resolve_action"] == "UPDATE"


def test_archive_and_service_files_are_not_targets(vault) -> None:
    _card(vault, "Life/archive/Переезд.md", "Переезд")
    _card(vault, "Life/_HOME.md", "Переезд")
    assert resolve_card(load_cards(vault), "Переезд", "Переезд", ["Raw/z.md"]).action == "ADD"

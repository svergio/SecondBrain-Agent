from __future__ import annotations

import json
from pathlib import Path

import pytest

from second_brain import card_identity, config
from second_brain.pipelines import curation, dedup_cards


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(config, "vault_families", lambda *a, **k: ["Entertainment", "new-ru-tech", "Life"])
    monkeypatch.setattr(card_identity, "is_protected_vault_rel", lambda rel: False)
    monkeypatch.setattr(dedup_cards, "snapshot_before_write", lambda *a, **k: "snap")
    for rel, title, body in (
        ("Entertainment/CS2- рынок скинов и доходы Valve.md", "CS2- рынок скинов и доходы Valve", "x" * 900),
        ("new-ru-tech/Рынок скинов CS2 и доходы Valve.md", "Рынок скинов CS2 и доходы Valve", "short"),
        ("Life/staging-остаться-в-КЗ.md", "staging-остаться-в-КЗ", ""),
        ("Life/staging-остаться-в-РБ.md", "staging-остаться-в-РБ", ""),
        ("Life/Заметка.md", "Заметка", "см. [[new-ru-tech/Рынок скинов CS2 и доходы Valve|скины]]"),
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'---\ntitle: "{title}"\n---\n\n# {title}\n\n{body}\n', encoding="utf-8")
    (tmp_path / "Raw/_machine").mkdir(parents=True)
    return tmp_path


def test_dry_run_reports_cs2_cluster_but_not_kz_rb(vault) -> None:
    assert dedup_cards.run_dedup_cards(vault)["clusters"] == 1
    [cluster] = json.loads((vault / dedup_cards.PLAN_REL).read_text(encoding="utf-8"))
    assert cluster["keep"] == "Entertainment/CS2- рынок скинов и доходы Valve.md"
    assert [m["rel"] for m in cluster["merge"]] == ["new-ru-tech/Рынок скинов CS2 и доходы Valve.md"]
    assert "КЗ" not in (vault / dedup_cards.REPORT_REL).read_text(encoding="utf-8")


def test_apply_merges_relinks_and_deletes_duplicate(vault, monkeypatch) -> None:
    dedup_cards.run_dedup_cards(vault)
    writes = []
    monkeypatch.setattr(curation, "synthesize_curated_note", lambda v, task, **k: writes.append(task) or {"ok": True})

    out = dedup_cards.run_dedup_cards(vault, apply=True)

    assert out["ok"] and writes[0]["aliases"] == ["Рынок скинов CS2 и доходы Valve"]
    assert not (vault / "new-ru-tech/Рынок скинов CS2 и доходы Valve.md").exists()
    assert "[[Entertainment/CS2- рынок скинов и доходы Valve|скины]]" in (vault / "Life/Заметка.md").read_text(encoding="utf-8")
    assert not (vault / dedup_cards.PLAN_REL).exists()


def test_failed_merge_stays_in_plan_for_retry(vault, monkeypatch) -> None:
    dedup_cards.run_dedup_cards(vault)
    monkeypatch.setattr(curation, "synthesize_curated_note", lambda v, task, **k: {"ok": False, "error": "llm down"})

    out = dedup_cards.run_dedup_cards(vault, apply=True)

    assert (out["ok"], out["failed"]) == (False, 1)
    assert (vault / "new-ru-tech/Рынок скинов CS2 и доходы Valve.md").exists()
    [cluster] = json.loads((vault / dedup_cards.PLAN_REL).read_text(encoding="utf-8"))
    assert [m["rel"] for m in cluster["merge"]] == ["new-ru-tech/Рынок скинов CS2 и доходы Valve.md"]


def test_apply_without_reviewed_plan_refuses(vault) -> None:
    assert dedup_cards.run_dedup_cards(vault, apply=True)["ok"] is False

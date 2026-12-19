from __future__ import annotations

from pathlib import Path

import pytest

from second_brain.pipelines import curation as cur


def _write_raw(vault: Path, name: str, title: str, user: str, assistant: str) -> Path:
    raw = vault / "Raw"
    raw.mkdir(parents=True, exist_ok=True)
    path = raw / name
    path.write_text(
        f"---\ntitle: {title}\nplatform: chatgpt\n---\n\n"
        f"```md\nUser\n{user}\n```\n\n"
        f"```md\nAssistant\n{assistant}\n```\n",
        encoding="utf-8",
    )
    return path


def test_raw_catalog_stores_short_cards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    _write_raw(tmp_path, "chatgpt-dwh-2026-01-01.md", "DWH pipeline", "Как настроить dbt?", "Use Airflow.")
    catalog = cur.build_or_update_raw_catalog(tmp_path, force=True)
    row = catalog[0]
    assert row["user_preview"]
    assert "dbt" in row["user_preview"]
    assert row["assistant_preview"]
    assert "Airflow" in row["assistant_preview"]
    assert len(row["user_preview"]) <= 600
    assert len(row["assistant_preview"]) <= 600


def test_raw_catalog_skips_unchanged_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    _write_raw(tmp_path, "chatgpt-dwh-2026-01-01.md", "DWH pipeline", "Как настроить dbt?", "Use Airflow.")
    cur.build_or_update_raw_catalog(tmp_path, force=True)
    calls = {"n": 0}
    orig = cur.summarize_raw_candidate

    def wrapped(vault: Path, path: Path):
        calls["n"] += 1
        return orig(vault, path)

    monkeypatch.setattr(cur, "summarize_raw_candidate", wrapped)
    cur.build_or_update_raw_catalog(tmp_path, force=False)
    assert calls["n"] == 0


def test_research_prompt_uses_disk_cards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain import config

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    path = _write_raw(
        tmp_path,
        "chatgpt-linkedin-2026-01-01.md",
        "LinkedIn перевод",
        "Переведи резюме для LinkedIn",
        "Here is the English version.",
    )
    cur.build_or_update_raw_catalog(tmp_path, force=True)
    captured: dict[str, str] = {}

    def fake_loop(task: str, **_kw):
        captured["task"] = task
        return {"ok": True, "answer": "KEEP Raw/chatgpt-linkedin-2026-01-01.md | resume | Карьера | -", "trace": []}

    monkeypatch.setattr(cur, "existing_families_overview", lambda vault, max_titles=3: [])
    monkeypatch.setattr(cur, "run_agent_loop", fake_loop)
    summaries = [{"rel": path.relative_to(tmp_path).as_posix(), "title": "LinkedIn перевод", "chars": path.stat().st_size}]
    digest = cur.research_curation_batch(tmp_path, summaries, executor_model="inkling-2-mini")
    assert "KEEP" in digest
    assert "Переведи резюме для LinkedIn" in captured["task"]
    assert "Here is the English version." in captured["task"]
    assert "obsidian_get" in captured["task"]
    assert "at most two" in captured["task"].lower()
    assert "once per candidate" in captured["task"].lower()


def test_research_persists_shard_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Raw").mkdir()
    monkeypatch.setattr(cur, "existing_families_overview", lambda vault, max_titles=3: [])
    monkeypatch.setattr(
        cur,
        "run_agent_loop",
        lambda task, **kw: {"ok": True, "answer": "NOISE Raw/c00.md | greeting", "trace": []},
    )
    digest = cur.research_curation_batch(
        tmp_path,
        [{"rel": "Raw/c00.md", "title": "hi", "chars": 20, "user_preview": "hi", "assistant_preview": "ok"}],
        executor_model="inkling-2-mini",
    )
    stored = cur.load_research_digest(tmp_path)
    assert digest in stored
    assert (tmp_path / "Raw" / "_machine" / "research-digest.md").is_file()


def test_research_tool_turn_caps_max_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Raw").mkdir()
    seen: dict[str, int] = {}

    def fake_loop(task: str, **kw):
        seen["max_tokens"] = int(kw.get("max_tokens") or 0)
        return {"ok": True, "answer": "KEEP Raw/c00.md | t | Homelab | -", "trace": []}

    monkeypatch.setattr(cur, "existing_families_overview", lambda vault, max_titles=3: [])
    monkeypatch.setattr(cur, "run_agent_loop", fake_loop)
    monkeypatch.setattr(cur.config, "pipeline_max_tokens", lambda name, default=None: 2048)
    cur.research_curation_batch(
        tmp_path,
        [{"rel": "Raw/c00.md", "title": "t", "chars": 20}],
        executor_model="inkling-2-mini",
    )
    assert 0 < seen["max_tokens"] <= 768


def test_research_shards_fit_chat_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Raw").mkdir()
    sizes: list[int] = []

    def fake_batch(_vault, shard, **_kw):
        sizes.append(len(shard))
        return f"KEEP {shard[0]['rel']} | t | Homelab | -"

    monkeypatch.setattr(cur, "research_curation_batch", fake_batch)
    monkeypatch.setattr(cur.config, "chat_slots", lambda: 3)
    monkeypatch.setattr(
        cur.config,
        "pipeline_int",
        lambda pipe, key, default=0: {"parallel_shards": 0, "max_candidates_per_shard": 10}.get(key, default),
    )
    summaries = [{"rel": f"Raw/c{i:02d}.md", "title": f"t{i}", "chars": 900} for i in range(35)]
    cur.research_curation_parallel(tmp_path, summaries, executor_model="inkling-2-mini")
    assert len(sizes) <= 3
    assert sum(sizes) == 35


def test_research_vault_rag_hits_are_compact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from second_brain import tools, vault_rag
    from second_brain.mainw_forensics import clear_call_context, set_call_context

    long_snip = "x" * 1800
    monkeypatch.setattr(
        vault_rag,
        "search",
        lambda vault, query, k=8: [{"path": "Homelab/iMac.md", "heading": "Display", "source": "fts", "score": 0.9, "snippet": long_snip}],
    )
    monkeypatch.setattr(tools.config, "vault_root", lambda: tmp_path)
    set_call_context(phase="curate-research", command="curate-raw")
    try:
        out = tools.tool_vault_rag("iMac Target Display", k=5)
    finally:
        clear_call_context()
    assert "Homelab/iMac.md" in out
    assert long_snip not in out
    assert len(out) < 800


def test_empty_research_falls_back_to_card_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Raw").mkdir()
    monkeypatch.setattr(cur, "existing_families_overview", lambda vault, max_titles=3: [])
    monkeypatch.setattr(
        cur,
        "run_agent_loop",
        lambda task, **kw: {"ok": True, "answer": "", "trace": []},
    )
    monkeypatch.setattr(cur, "_force_research_answer", lambda *a, **k: "")
    digest = cur.research_curation_batch(
        tmp_path,
        [
            {
                "rel": "Raw/c00.md",
                "title": "iMac Target Display",
                "chars": 20,
                "user_preview": "iMac",
                "assistant_preview": "ok",
                "decision_action_hint": "single_note",
                "decision_family_hint": "Homelab",
            }
        ],
        executor_model="inkling-2-mini",
    )
    assert "KEEP Raw/c00.md" in digest
    assert "Homelab" in digest


def test_research_vault_rag_caps_hit_count(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from second_brain import tools, vault_rag
    from second_brain.mainw_forensics import clear_call_context, set_call_context

    seen: dict[str, int] = {}

    def fake_search(vault, query, k=8):
        seen["k"] = k
        return [{"path": "Homelab/iMac.md", "heading": "Display", "source": "fts", "score": 0.9, "snippet": "short"}]

    monkeypatch.setattr(vault_rag, "search", fake_search)
    monkeypatch.setattr(tools.config, "vault_root", lambda: tmp_path)
    set_call_context(phase="curate-research", command="curate-raw")
    try:
        tools.tool_vault_rag("iMac Target Display", k=8)
    finally:
        clear_call_context()
    assert seen["k"] <= 3

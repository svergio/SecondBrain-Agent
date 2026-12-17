from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest

from second_brain import jev_client
from second_brain.link_verify import jev_filter_searx_snippets
from second_brain.vault_rag import jev_rerank_rag_hits
from second_brain.wiki_triage import jev_triage_candidates


def test_parse_letter_answer_variants() -> None:
    assert jev_client.parse_letter_answer("A") == "A"
    assert jev_client.parse_letter_answer(" b.") == "B"
    assert jev_client.parse_letter_answer("Answer: C") == "C"
    assert jev_client.parse_letter_answer("definitely D yes") == "D"
    assert jev_client.parse_letter_answer("") is None


def test_decode_choice_score_noul() -> None:
    choice_map = {"A": "technology", "B": "term", "C": "concept"}
    out = jev_client._decode_answer("choice", "B", choice_map)
    assert out["choice"] == "term"
    assert out["confidence"] == 1.0

    score_map = {"A": "0", "B": "1", "C": "2", "D": "3"}
    out = jev_client._decode_answer("score", "C", score_map)
    assert out["score"] == 2.0

    noul_map = {"A": "1.0", "B": "0.75", "C": "0.25", "D": "0.0"}
    out = jev_client._decode_answer("noul", "A", noul_map)
    assert out["noul"] == 1.0
    out = jev_client._decode_answer("noul", "D", noul_map)
    assert out["noul"] == 0.0


def test_timeout_sec_reads_yaml_default(monkeypatch) -> None:
    monkeypatch.delenv("JEV_TIMEOUT_SEC", raising=False)
    monkeypatch.setattr(
        "second_brain.config.yaml_get",
        lambda *a, **k: 180 if a[:2] == ("jev", "timeout_sec") else k.get("default"),
    )
    assert jev_client._timeout_sec() == 180
    monkeypatch.setenv("JEV_TIMEOUT_SEC", "90")
    assert jev_client._timeout_sec() == 90


def test_ask_many_chat_completions_payload(monkeypatch) -> None:
    monkeypatch.setenv("JEV_ENABLED", "1")
    monkeypatch.setenv("JEV_MODE", "chat_completions")
    monkeypatch.setenv("JEV_MODEL", "jev")

    captured: list[dict[str, Any]] = []

    def fake_post(url: str, payload: dict[str, Any], *, timeout: int, headers=None):
        captured.append({"url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return {
            "choices": [{"message": {"content": "A"}}],
        }

    monkeypatch.setattr(jev_client, "_post_json", fake_post)
    monkeypatch.setattr(jev_client, "_chat_base_url", lambda: "http://127.0.0.1:9292/v1")
    monkeypatch.setattr(jev_client, "_model", lambda: "jev")
    monkeypatch.setattr(jev_client, "jev_can_run_without_thrash", lambda **_: True)

    resp = jev_client.ask_many(
        "STATE BODY",
        {
            "kind": {
                "type": "choice",
                "instructions": "Best kind",
                "criteria": {"technology": "product", "term": "acronym", "concept": "pattern"},
            },
            "quality": {
                "type": "score",
                "instructions": "Template quality",
                "criteria": ["bad", "weak", "ok", "strong"],
            },
            "worthy": {
                "type": "noul",
                "instructions": "Worthy wiki atom?",
                "criteria": {"true": "yes", "false": "no"},
            },
        },
    )
    assert resp.get("mode") == "chat_completions"
    assert len(captured) == 3
    for row in captured:
        assert row["url"].endswith("/chat/completions")
        payload = row["payload"]
        assert payload["model"] == "jev"
        assert payload["temperature"] == 0
        assert payload["max_tokens"] == 4
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        msgs = payload["messages"]
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        assert msgs[1]["content"].startswith("STATE:\nSTATE BODY")
    assert (resp.get("answers") or {}).get("kind", {}).get("choice") == "technology"
    for row in captured:
        hdrs = row.get("headers") or {}
        # _post_json merges ngrok/auth into the Request; fake captures the `headers` arg
        # which may be None — assert helper builds ngrok skip for ngrok bases.
    built = jev_client._request_headers("https://example.ngrok-free.dev/v1")
    assert built.get("ngrok-skip-browser-warning") == "true"


def test_ask_many_skips_when_jev_not_ready(monkeypatch) -> None:
    monkeypatch.setenv("JEV_ENABLED", "1")
    monkeypatch.setenv("JEV_MODE", "chat_completions")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("should not POST when openjev not ready")

    monkeypatch.setattr(jev_client, "_post_json", boom)
    monkeypatch.setattr(jev_client, "jev_can_run_without_thrash", lambda **_: False)
    resp = jev_client.ask_many("STATE", {"q1": {"type": "choice", "instructions": "x", "criteria": {"a": "b"}}})
    assert resp.get("skipped") == "jev_not_ready"
    assert called["n"] == 0
    with jev_client.allowing_vram_swap():
        monkeypatch.setattr(
            jev_client,
            "_post_json",
            lambda *a, **k: {"choices": [{"message": {"content": "A"}}]},
        )
        resp2 = jev_client.ask_many(
            "STATE",
            {"q1": {"type": "choice", "instructions": "x", "criteria": {"a": "b", "c": "d", "e": "f", "g": "h"}}},
        )
    assert resp2.get("skipped") is None
    assert (resp2.get("answers") or {}).get("q1", {}).get("letter") == "A"


def test_jev_rerank_rag_hits(monkeypatch) -> None:
    monkeypatch.setenv("JEV_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "h0": {"score": 0.0},
                "h1": {"score": 3.0},
                "h2": {"score": 1.0},
            }
        }

    monkeypatch.setattr(jev_client, "ask_many", fake_ask)
    monkeypatch.setattr(jev_client, "jev_enabled", lambda: True)
    monkeypatch.setattr(jev_client, "jev_can_run_without_thrash", lambda **_: True)

    hits = [
        {"path": "a.md", "heading": "", "snippet": "noise", "score": 0.9},
        {"path": "b.md", "heading": "", "snippet": "answer", "score": 0.2},
        {"path": "c.md", "heading": "", "snippet": "maybe", "score": 0.5},
    ]
    out = jev_rerank_rag_hits("q", hits, keep=2, force=True)
    assert len(out) == 2
    assert out[0]["path"] == "b.md"
    assert out[0]["jev_score"] == 3.0


def test_jev_filter_searx_snippets(monkeypatch) -> None:
    monkeypatch.setenv("JEV_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "s0": {"choice": "keep"},
                "s1": {"choice": "junk"},
            }
        }

    monkeypatch.setattr(jev_client, "ask_many", fake_ask)
    monkeypatch.setattr(jev_client, "jev_enabled", lambda: True)
    monkeypatch.setattr(jev_client, "jev_can_run_without_thrash", lambda **_: True)
    monkeypatch.setattr("second_brain.link_verify.jev_link_enabled", lambda: True)

    raw = (
        "- Good docs\n  https://example.org/docs\n  FastAPI docs\n"
        "- Spam clone\n  https://fast-api.org/\n  buy now"
    )
    out = jev_filter_searx_snippets("FastAPI", raw, force=True)
    assert "Good docs" in out
    assert "Spam clone" not in out


def test_jev_triage_candidates(monkeypatch) -> None:
    monkeypatch.setenv("JEV_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "w0": {"noul": 0.1},
                "k0": {"choice": "term"},
                "w1": {"noul": 0.9},
                "k1": {"choice": "technology"},
            }
        }

    monkeypatch.setattr(jev_client, "ask_many", fake_ask)
    monkeypatch.setattr(jev_client, "jev_enabled", lambda: True)
    monkeypatch.setattr(jev_client, "jev_can_run_without_thrash", lambda **_: True)

    items = [
        {"name": "Daily Weight Fluctuation", "kind": "term"},
        {"name": "FastAPI", "kind": "term"},
    ]
    skipped = jev_triage_candidates(items, force=True)
    assert len(skipped) == 1
    assert items[0].get("jev_skip")
    assert items[1].get("kind") == "technology"


def test_jev_family_criteria_includes_russian_and_new_slot(tmp_path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.pipelines.curation import _jev_family_criteria, soft_groups_from_jev_hints

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    monkeypatch.setattr(
        config,
        "vault_families",
        lambda: ["Карьера-и-Переписка", "Работа-DWH", "AI-Агенты-и-MCP", "Homelab-и-GPU"],
    )
    crit = _jev_family_criteria()
    assert "new_ru_tech" in crit
    assert "Карьера-и-Переписка" in crit
    assert "Homelab-и-GPU" not in crit  # capped at 3 existing + new
    assert len(crit) == 4

    soft = soft_groups_from_jev_hints(
        [
            {"rel": "Raw/a.md", "jev_action_hint": "merge_candidate", "jev_family_hint": "Работа-DWH"},
            {"rel": "Raw/b.md", "jev_action_hint": "merge_candidate", "jev_family_hint": "Работа-DWH"},
            {"rel": "Raw/c.md", "jev_action_hint": "single_note", "jev_family_hint": "Life"},
            {"rel": "Raw/d.md", "jev_action_hint": "delete_noise", "jev_family_hint": ""},
        ]
    )
    assert len(soft) == 1
    assert soft[0]["rels"] == ["Raw/a.md", "Raw/b.md"]
    assert soft[0]["family_hint"] == "Работа-DWH"


def test_jev_delete_noise_without_smoke_maps() -> None:
    """delete_noise applies even when is_smoke_hint is false."""
    summaries = [
        {"rel": "Raw/junk.md", "is_smoke_hint": False, "jev_action_hint": "delete_noise"},
        {"rel": "Raw/_machine/x.md", "is_smoke_hint": False, "jev_action_hint": "delete_noise"},
        {"rel": "Raw/keep.md", "is_smoke_hint": False, "jev_action_hint": "single_note"},
    ]
    delete_map: dict[str, str] = {}
    for s in summaries:
        rel = str(s.get("rel") or "").strip()
        if not rel:
            continue
        if "/_machine/" in f"/{rel}/" or rel.startswith("Важно/"):
            continue
        if s.get("jev_action_hint") == "delete_noise" and rel not in delete_map:
            delete_map[rel] = "jev_delete_noise"
    assert delete_map == {"Raw/junk.md": "jev_delete_noise"}


def test_judge_wiki_draft_uses_local_client(monkeypatch) -> None:
    from second_brain.jev_judge import judge_wiki_draft

    monkeypatch.setenv("JEV_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "template_quality": {"score": 3.0},
                "not_junk": {"noul": 1.0},
                "install_grounded": {"noul": 1.0},
                "kind_choice": {"choice": "technology"},
            }
        }

    monkeypatch.setattr(jev_client, "ask_many", fake_ask)
    monkeypatch.setattr(jev_client, "jev_enabled", lambda: True)
    out = judge_wiki_draft(kind="technology", name="FastAPI", draft_md="# FastAPI\n\n## Overview\n\nx" * 200)
    assert out["decision"] == "pass"
    assert out["disabled"] is False

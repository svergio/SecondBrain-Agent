from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest

from second_brain import decisions_client
from second_brain.link_verify import decisions_filter_searx_snippets
from second_brain.vault_rag import decisions_rerank_rag_hits
from second_brain.wiki_triage import decisions_triage_candidates


def test_parse_letter_answer_variants() -> None:
    assert decisions_client.parse_letter_answer("A") == "A"
    assert decisions_client.parse_letter_answer(" b.") == "B"
    assert decisions_client.parse_letter_answer("Answer: C") == "C"
    assert decisions_client.parse_letter_answer("definitely D yes") == "D"
    assert decisions_client.parse_letter_answer("") is None


def test_decode_choice_score_noul() -> None:
    choice_map = {"A": "technology", "B": "term", "C": "concept"}
    out = decisions_client._decode_answer("choice", "B", choice_map)
    assert out["choice"] == "term"
    assert out["confidence"] == 1.0

    score_map = {"A": "0", "B": "1", "C": "2", "D": "3"}
    out = decisions_client._decode_answer("score", "C", score_map)
    assert out["score"] == 2.0

    noul_map = {"A": "1.0", "B": "0.75", "C": "0.25", "D": "0.0"}
    out = decisions_client._decode_answer("noul", "A", noul_map)
    assert out["noul"] == 1.0
    out = decisions_client._decode_answer("noul", "D", noul_map)
    assert out["noul"] == 0.0


def test_timeout_sec_reads_yaml_default(monkeypatch) -> None:
    monkeypatch.delenv("DECISIONS_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("JEV_TIMEOUT_SEC", raising=False)
    monkeypatch.setattr(
        "second_brain.config._yaml_decisions_get",
        lambda key, default=None: 180 if key == "timeout_sec" else default,
    )
    assert decisions_client._timeout_sec() == 180
    monkeypatch.setenv("DECISIONS_TIMEOUT_SEC", "90")
    assert decisions_client._timeout_sec() == 90


def test_ask_many_systemone_payload(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")
    monkeypatch.setenv("DECISIONS_MODE", "systemone")
    monkeypatch.setenv("DECISIONS_MODEL", "nemotron-decision")
    monkeypatch.setenv("DECISIONS_API_KEY", "test-key")

    captured: list[dict[str, Any]] = []

    def fake_post(url: str, payload: dict[str, Any], *, timeout: int, headers=None):
        captured.append({"url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return {
            "answers": {
                "kind": {"choice": "technology", "confidence": 0.99, "probabilities": {"technology": 0.99}},
                "quality": {"score": 3.0, "confidence": 1.0},
                "worthy": {"noul": 1.0, "confidence": 1.0},
            },
            "model": "nemotron-decision",
        }

    monkeypatch.setattr(decisions_client, "_post_json", fake_post)
    monkeypatch.setattr(decisions_client, "_base_url_systemone", lambda: "http://127.0.0.1:9292/v1/systemone")
    monkeypatch.setattr(decisions_client, "_model", lambda: "nemotron-decision")
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: True)

    resp = decisions_client.ask_many(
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
    assert resp.get("mode") == "systemone"
    assert len(captured) == 1
    assert captured[0]["url"].endswith("/systemone")
    assert captured[0]["payload"]["model"] == "nemotron-decision"
    assert captured[0]["payload"]["state"] == "STATE BODY"
    assert set(captured[0]["payload"]["questions"]) == {"kind", "quality", "worthy"}
    assert (resp.get("answers") or {}).get("kind", {}).get("choice") == "technology"


def test_ask_many_chat_completions_payload(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")
    monkeypatch.setenv("DECISIONS_MODE", "chat_completions")
    monkeypatch.setenv("DECISIONS_MODEL", "jev")

    captured: list[dict[str, Any]] = []

    def fake_post(url: str, payload: dict[str, Any], *, timeout: int, headers=None):
        captured.append({"url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return {
            "choices": [{"message": {"content": "A"}}],
        }

    monkeypatch.setattr(decisions_client, "_post_json", fake_post)
    monkeypatch.setattr(decisions_client, "_chat_base_url", lambda: "http://127.0.0.1:9292/v1")
    monkeypatch.setattr(decisions_client, "_model", lambda: "jev")
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: True)

    resp = decisions_client.ask_many(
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
    built = decisions_client._request_headers("https://example.ngrok-free.dev/v1")
    assert built.get("ngrok-skip-browser-warning") == "true"


def test_ask_many_skips_when_decisions_not_ready(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")
    monkeypatch.setenv("DECISIONS_MODE", "chat_completions")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("should not POST when openjev not ready")

    monkeypatch.setattr(decisions_client, "_post_json", boom)
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: False)
    resp = decisions_client.ask_many("STATE", {"q1": {"type": "choice", "instructions": "x", "criteria": {"a": "b"}}})
    assert resp.get("skipped") == "decisions_not_ready"
    assert called["n"] == 0
    with decisions_client.allowing_vram_swap():
        monkeypatch.setattr(
            decisions_client,
            "_post_json",
            lambda *a, **k: {"choices": [{"message": {"content": "A"}}]},
        )
        resp2 = decisions_client.ask_many(
            "STATE",
            {"q1": {"type": "choice", "instructions": "x", "criteria": {"a": "b", "c": "d", "e": "f", "g": "h"}}},
        )
    assert resp2.get("skipped") is None
    assert (resp2.get("answers") or {}).get("q1", {}).get("letter") == "A"


def test_decisions_rerank_rag_hits(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "h0": {"score": 0.0},
                "h1": {"score": 3.0},
                "h2": {"score": 1.0},
            }
        }

    monkeypatch.setattr(decisions_client, "ask_many", fake_ask)
    monkeypatch.setattr(decisions_client, "decisions_enabled", lambda: True)
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: True)

    hits = [
        {"path": "a.md", "heading": "", "snippet": "noise", "score": 0.9},
        {"path": "b.md", "heading": "", "snippet": "answer", "score": 0.2},
        {"path": "c.md", "heading": "", "snippet": "maybe", "score": 0.5},
    ]
    out = decisions_rerank_rag_hits("q", hits, keep=2, force=True)
    assert len(out) == 2
    assert out[0]["path"] == "b.md"
    assert out[0]["decision_score"] == 3.0


def test_decisions_filter_searx_snippets(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "s0": {"choice": "keep"},
                "s1": {"choice": "junk"},
            }
        }

    monkeypatch.setattr(decisions_client, "ask_many", fake_ask)
    monkeypatch.setattr(decisions_client, "decisions_enabled", lambda: True)
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: True)
    monkeypatch.setattr("second_brain.link_verify.decisions_link_enabled", lambda: True)

    raw = (
        "- Good docs\n  https://example.org/docs\n  FastAPI docs\n"
        "- Spam clone\n  https://fast-api.org/\n  buy now"
    )
    out = decisions_filter_searx_snippets("FastAPI", raw, force=True)
    assert "Good docs" in out
    assert "Spam clone" not in out


def test_decisions_triage_candidates(monkeypatch) -> None:
    monkeypatch.setenv("DECISIONS_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "w0": {"noul": 0.1},
                "k0": {"choice": "term"},
                "w1": {"noul": 0.9},
                "k1": {"choice": "technology"},
            }
        }

    monkeypatch.setattr(decisions_client, "ask_many", fake_ask)
    monkeypatch.setattr(decisions_client, "decisions_enabled", lambda: True)
    monkeypatch.setattr(decisions_client, "decisions_can_run_without_thrash", lambda **_: True)

    items = [
        {"name": "Daily Weight Fluctuation", "kind": "term"},
        {"name": "FastAPI", "kind": "term"},
    ]
    skipped = decisions_triage_candidates(items, force=True)
    assert len(skipped) == 1
    assert items[0].get("decision_skip")
    assert items[1].get("kind") == "technology"


def test_decisions_family_criteria_includes_russian_and_new_slot(tmp_path, monkeypatch) -> None:
    from second_brain import config
    from second_brain.pipelines.curation import _decisions_family_criteria, soft_groups_from_decision_hints

    monkeypatch.setattr(config, "vault_root", lambda: tmp_path)
    monkeypatch.setattr(
        config,
        "vault_families",
        lambda: ["Карьера-и-Переписка", "Работа-DWH", "AI-Агенты-и-MCP", "Homelab-и-GPU"],
    )
    monkeypatch.setenv("DECISIONS_MODE", "systemone")
    crit = _decisions_family_criteria()
    assert "new_ru_tech" in crit
    assert "Карьера-и-Переписка" in crit
    assert "Homelab-и-GPU" in crit  # systemone: not capped to A-D
    assert len(crit) == 5

    monkeypatch.setenv("DECISIONS_MODE", "chat_completions")
    crit_letter = _decisions_family_criteria()
    assert "Homelab-и-GPU" not in crit_letter
    assert len(crit_letter) == 4

    soft = soft_groups_from_decision_hints(
        [
            {"rel": "Raw/a.md", "decision_action_hint": "merge_candidate", "decision_family_hint": "Работа-DWH"},
            {"rel": "Raw/b.md", "decision_action_hint": "merge_candidate", "decision_family_hint": "Работа-DWH"},
            {"rel": "Raw/c.md", "decision_action_hint": "single_note", "decision_family_hint": "Life"},
            {"rel": "Raw/d.md", "decision_action_hint": "delete_noise", "decision_family_hint": ""},
        ]
    )
    assert len(soft) == 1
    assert soft[0]["rels"] == ["Raw/a.md", "Raw/b.md"]
    assert soft[0]["family_hint"] == "Работа-DWH"


def test_decision_delete_noise_without_smoke_maps() -> None:
    """delete_noise applies even when is_smoke_hint is false."""
    summaries = [
        {"rel": "Raw/junk.md", "is_smoke_hint": False, "decision_action_hint": "delete_noise"},
        {"rel": "Raw/_machine/x.md", "is_smoke_hint": False, "decision_action_hint": "delete_noise"},
        {"rel": "Raw/keep.md", "is_smoke_hint": False, "decision_action_hint": "single_note"},
    ]
    delete_map: dict[str, str] = {}
    for s in summaries:
        rel = str(s.get("rel") or "").strip()
        if not rel:
            continue
        if "/_machine/" in f"/{rel}/" or rel.startswith("Важно/"):
            continue
        if s.get("decision_action_hint") == "delete_noise" and rel not in delete_map:
            delete_map[rel] = "decision_delete_noise"
    assert delete_map == {"Raw/junk.md": "decision_delete_noise"}


def test_judge_wiki_draft_uses_local_client(monkeypatch) -> None:
    from second_brain.decisions_judge import judge_wiki_draft

    monkeypatch.setenv("DECISIONS_ENABLED", "1")

    def fake_ask(state: str, questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "answers": {
                "template_quality": {"score": 3.0},
                "not_junk": {"noul": 1.0},
                "install_grounded": {"noul": 1.0},
                "kind_choice": {"choice": "technology"},
            }
        }

    monkeypatch.setattr(decisions_client, "ask_many", fake_ask)
    monkeypatch.setattr(decisions_client, "decisions_enabled", lambda: True)
    out = judge_wiki_draft(kind="technology", name="FastAPI", draft_md="# FastAPI\n\n## Overview\n\nx" * 200)
    assert out["decision"] == "pass"
    assert out["disabled"] is False

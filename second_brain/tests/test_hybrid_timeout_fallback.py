from __future__ import annotations

from second_brain import config
from second_brain.pipelines.hybrid_orchestrate import fallback_plan


def test_chat_http_retries_skip_long_windows() -> None:
    assert config.chat_http_retries(60) == 1
    assert config.chat_http_retries(180) == 0
    assert config.chat_http_retries(600) == 0
    assert config.chat_http_retries(86400) == 0


def test_adaptive_timeout_honors_pipeline_uncapped(monkeypatch) -> None:
    monkeypatch.setattr(config, "pipeline_timeout_sec", lambda *_a, **_k: 86400.0)
    to = config.adaptive_chat_timeout_sec(pipeline="hybrid_planner", steps=24, input_chars=40_000)
    assert to == 86400.0


def test_adaptive_timeout_grows_with_steps(monkeypatch) -> None:
    monkeypatch.setattr(config, "pipeline_timeout_sec", lambda *_a, **_k: 600.0)
    monkeypatch.setattr(config, "provider_timeout_sec", lambda: 600)
    short = config.adaptive_chat_timeout_sec(pipeline="hybrid_planner", steps=1, input_chars=100)
    long = config.adaptive_chat_timeout_sec(pipeline="hybrid_planner", steps=24, input_chars=100)
    assert long >= short
    assert long >= 24 * 180


def test_fallback_drains_wiki_when_pending_below_old_idle_floor() -> None:
    snap = {
        "busy": {},
        "wiki_stats": {"pending": 33},
        "distill_backlog": 0,
        "root_bots": 0,
        "promote_queued": 0,
        "searx": "ok",
        "raw_remaining_flat": 0,
        "raw_stats": {"review": 0, "failed": 0},
    }
    plan = fallback_plan(snap)
    assert plan.action == "run"
    assert plan.command == "wiki-write"
    assert plan.source == "fallback"


def test_fallback_gap_fill_when_no_pending(monkeypatch) -> None:
    monkeypatch.setenv("HYBRID_IDLE_WIKI_PENDING", "0")
    snap = {
        "busy": {},
        "wiki_stats": {"pending": 0},
        "distill_backlog": 0,
        "root_bots": 0,
        "promote_queued": 0,
        "searx": "ok",
        "raw_remaining_flat": 0,
        "raw_stats": {"review": 0, "failed": 0},
    }
    plan = fallback_plan(snap)
    assert plan.action == "run"
    assert plan.command in {"wiki-search", "status"}


def test_stop_guard_allows_true_idle() -> None:
    from second_brain.pipelines.hybrid_orchestrate import HybridPlan, _guard_stop_plan

    snap = {
        "busy": {},
        "wiki_stats": {"pending": 0},
        "distill_backlog": 0,
        "root_bots": 0,
        "promote_queued": 0,
        "searx": "ok",
        "raw_remaining_flat": 0,
        "raw_stats": {"review": 0, "failed": 0},
    }
    plan = HybridPlan("stop", "", "idle", 0, 0, "stop_idle")
    out = _guard_stop_plan(plan, snap)
    assert out.action == "stop"
    assert out.source == "stop_idle"

"""Offline checks for model broker token budgets and queue grouping."""

from __future__ import annotations

from pathlib import Path

from second_brain.model_broker import (
    ModelBroker,
    clamp_token_budget,
    heuristic_token_budget,
)
from second_brain.safety import is_protected_vault_rel


def test_heuristic_token_budget_scales() -> None:
    assert heuristic_token_budget(source_count=1, total_chars=500) == 16384
    assert heuristic_token_budget(source_count=2, total_chars=20_000, code_blocks_count=2) >= 24576
    assert heuristic_token_budget(source_count=5, total_chars=80_000, code_lines_total=120) >= 24576
    assert heuristic_token_budget(source_count=7, total_chars=200_000, code_lines_total=250) == 32768


def test_clamp_token_budget() -> None:
    assert clamp_token_budget(8192) == 8192
    assert clamp_token_budget(9000) in (8192, 12288)
    assert clamp_token_budget("nope", default=16384) == 16384


def test_broker_enqueue_drain_without_llm(tmp_path: Path | None = None) -> None:
    root = Path(tmp_path) if tmp_path else Path("/tmp/sb-broker-test")
    root = Path(str(root))
    (root / "Raw" / "_machine").mkdir(parents=True, exist_ok=True)
    broker = ModelBroker(root, persist=True)
    j1 = broker.enqueue("qwen4-35b-iq2", "decide", {"n": 1})
    j2 = broker.enqueue("qwen4-35b-iq2", "synth", {"n": 2})
    assert j1 and j2
    assert broker.queue_size("qwen4-35b-iq2") == 2
    seen: list[str] = []

    def handler(job: dict) -> dict:
        seen.append(str(job.get("stage")))
        return {"ok": True}

    # skip switch/warmup — offline unit path
    out = broker.drain_model_queue("qwen4-35b-iq2", handler, ensure_switch=False)
    assert len(out) == 2
    assert seen == ["decide", "synth"]
    assert broker.queue_size("qwen4-35b-iq2") == 0


def test_protected_rel() -> None:
    assert is_protected_vault_rel("Важно/Personal.md")
    assert is_protected_vault_rel("Raw/скрины/a.png")
    assert not is_protected_vault_rel("Startups/Note.md")


if __name__ == "__main__":
    import tempfile

    test_heuristic_token_budget_scales()
    test_clamp_token_budget()
    with tempfile.TemporaryDirectory() as td:
        test_broker_enqueue_drain_without_llm(Path(td))
    test_protected_rel()
    print("ok")

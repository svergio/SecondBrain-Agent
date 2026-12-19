from __future__ import annotations

from typing import Any
from unittest.mock import patch

from second_brain.slot_watchdog import SlotWatchdog


def _slot(task: int, processed: int, decoded: int, busy: bool = True) -> dict[str, Any]:
    return {
        "id": 1,
        "is_processing": busy,
        "id_task": task,
        "n_prompt_tokens_processed": processed,
        "next_token": [{"n_decoded": decoded}],
    }


def _dog(states: list[list[dict[str, Any]] | None], unloaded: list[str]) -> tuple[SlotWatchdog, list[float]]:
    now = [0.0]
    it = iter(states)
    dog = SlotWatchdog(
        stuck_sec=600,
        running=lambda: ["qwen"],
        slots=lambda _m: next(it),
        unload=lambda m: unloaded.append(m) or {"ok": True},
        clock=lambda: now[0],
    )
    return dog, now


def test_unloads_frozen_slot() -> None:
    unloaded: list[str] = []
    dog, now = _dog([[_slot(12, 0, 0)]] * 3, unloaded)
    dog.check_once()
    now[0] = 300
    assert dog.check_once() == []
    now[0] = 601
    assert dog.check_once() == ["qwen"]
    assert unloaded == ["qwen"]


def test_progressing_prefill_is_left_alone() -> None:
    unloaded: list[str] = []
    dog, now = _dog([[_slot(12, i * 2048, 0)] for i in range(5)], unloaded)
    for t in range(5):
        now[0] = t * 400
        dog.check_once()
    assert unloaded == []


def test_idle_slot_resets_timer() -> None:
    unloaded: list[str] = []
    dog, now = _dog([[_slot(12, 0, 0)], [_slot(12, 0, 0, busy=False)], [_slot(12, 0, 0)], [_slot(12, 0, 0)]], unloaded)
    dog.check_once()
    now[0] = 500
    dog.check_once()
    now[0] = 700
    dog.check_once()
    now[0] = 1000
    assert dog.check_once() == []


def test_unresponsive_slots_keep_clock_running() -> None:
    unloaded: list[str] = []
    dog, now = _dog([[_slot(36, 0, 0)], None, None], unloaded)
    dog.check_once()
    now[0] = 300
    assert dog.check_once() == []
    now[0] = 601
    assert dog.check_once() == ["qwen"]


def test_swap_unload_falls_back_to_llama_swap_api() -> None:
    from second_brain import omlx_models

    calls: list[tuple[str, str]] = []

    def fake_post(base: str, path: str, **_kw: Any) -> dict[str, Any]:
        calls.append((base, path))
        if path.startswith("/models/"):
            return {"ok": False, "error": "HTTP 404"}
        return {"ok": True}

    with patch.object(omlx_models, "_post_on_base", side_effect=fake_post):
        out = omlx_models.swap_unload_model("qwen4-35b-iq2", base_url="http://h:9292/v1")
    assert out == {"ok": True}
    assert calls[-1] == ("http://h:9292", "/api/models/unload/qwen4-35b-iq2")

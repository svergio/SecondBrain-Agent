from __future__ import annotations

import threading
import time


def test_chat_slots_capacity_and_rotate_blocks() -> None:
    from second_brain import chat_slots as cs

    cs.set_chat_slots_for_tests(2)
    try:
        entered = threading.Event()
        release_chats = threading.Event()
        rotate_started = threading.Event()
        rotate_done = threading.Event()
        errors: list[str] = []

        def hold_chat() -> None:
            try:
                with cs.chat_slot():
                    entered.set()
                    release_chats.wait(timeout=5)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"chat:{exc}")

        def do_rotate() -> None:
            try:
                # wait until both chats held
                while cs.active_chat_count() < 2:
                    time.sleep(0.01)
                rotate_started.set()
                with cs.rotate_exclusive():
                    if cs.active_chat_count() != 0:
                        errors.append(f"rotate saw active={cs.active_chat_count()}")
                    time.sleep(0.05)
                rotate_done.set()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"rotate:{exc}")

        t1 = threading.Thread(target=hold_chat)
        t2 = threading.Thread(target=hold_chat)
        tr = threading.Thread(target=do_rotate)
        t1.start()
        t2.start()
        # ensure both slots taken
        deadline = time.time() + 2
        while cs.active_chat_count() < 2 and time.time() < deadline:
            time.sleep(0.01)
        assert cs.active_chat_count() == 2
        tr.start()
        assert rotate_started.wait(timeout=2)
        # rotate must block while chats held
        time.sleep(0.1)
        assert not rotate_done.is_set()
        release_chats.set()
        assert rotate_done.wait(timeout=3)
        t1.join(timeout=3)
        t2.join(timeout=3)
        tr.join(timeout=3)
        assert not errors, errors
    finally:
        cs.set_chat_slots_for_tests(None)


def test_chat_slots_one_is_serial() -> None:
    from second_brain import chat_slots as cs

    cs.set_chat_slots_for_tests(1)
    try:
        order: list[str] = []
        barrier = threading.Event()

        def worker(name: str) -> None:
            with cs.chat_slot():
                order.append(f"{name}-in")
                if name == "a":
                    barrier.set()
                    time.sleep(0.08)
                else:
                    barrier.wait(timeout=2)
                order.append(f"{name}-out")

        ta = threading.Thread(target=worker, args=("a",))
        tb = threading.Thread(target=worker, args=("b",))
        ta.start()
        time.sleep(0.02)
        tb.start()
        ta.join(timeout=3)
        tb.join(timeout=3)
        # With 1 slot, b cannot enter until a exits
        assert order.index("a-out") < order.index("b-in")
    finally:
        cs.set_chat_slots_for_tests(None)


def test_nested_rotate_exclusive() -> None:
    from second_brain import chat_slots as cs

    cs.set_chat_slots_for_tests(2)
    try:
        with cs.rotate_exclusive():
            assert cs.is_rotating()
            with cs.rotate_exclusive():
                assert cs.is_rotating()
            assert cs.is_rotating()
        assert not cs.is_rotating()
    finally:
        cs.set_chat_slots_for_tests(None)


def test_config_chat_slots(monkeypatch) -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOTS", "2")
    assert config.chat_slots() == 2
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOTS", "99")
    assert config.chat_slots() == 8
    monkeypatch.delenv("SECOND_BRAIN_CHAT_SLOTS", raising=False)
    config.invalidate_yaml_cache()
    n = config.chat_slots()
    assert 1 <= n <= 8


def _measure_peak(tasks: list[tuple[int, int]], *, slots: int, max_chars: int, max_kv: int, monkeypatch) -> int:
    from concurrent.futures import ThreadPoolExecutor

    from second_brain import chat_slots as cs

    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", str(max_chars))
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", str(max_kv))
    cs.set_chat_slots_for_tests(slots)
    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "done": 0}

    def run_one(spec: tuple[int, int]) -> None:
        chars, max_tok = spec
        with cs.chat_slot(input_chars=chars, max_tokens=max_tok):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.06)
            with lock:
                state["now"] -= 1
                state["done"] += 1

    try:
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            list(pool.map(run_one, tasks))
        assert state["done"] == len(tasks)
        return state["peak"]
    finally:
        cs.set_chat_slots_for_tests(None)


def test_small_prompts_parallelize_while_heavy_prompts_serialize(monkeypatch) -> None:
    light = [(20_000, 16_384), (20_000, 16_384), (20_000, 16_384)]
    assert _measure_peak(light, slots=3, max_chars=80_000, max_kv=170_000, monkeypatch=monkeypatch) == 3

    sblive2_heavy = [(58_037, 32_768), (98_042, 49_152), (63_730, 49_152)]
    assert _measure_peak(sblive2_heavy, slots=3, max_chars=80_000, max_kv=170_000, monkeypatch=monkeypatch) == 1


def test_unified_kv_budget_throttles_large_max_tokens(monkeypatch) -> None:
    fits_two = [(25_000, 32_768), (25_000, 32_768)]
    assert _measure_peak(fits_two, slots=3, max_chars=200_000, max_kv=100_000, monkeypatch=monkeypatch) == 2

    exceeds_kv = [(25_000, 49_152), (25_000, 49_152)]
    assert _measure_peak(exceeds_kv, slots=3, max_chars=200_000, max_kv=100_000, monkeypatch=monkeypatch) == 1


def test_available_context_tokens_subtracts_other_slots_kv(monkeypatch) -> None:
    from second_brain import chat_slots as cs
    from second_brain.context_compress import compute_dynamic_output_limit

    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "200000")
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", "180000")
    cs.set_chat_slots_for_tests(3)
    slot1_in = threading.Event()
    release = threading.Event()
    observed: dict[str, int] = {}

    def holder() -> None:
        with cs.chat_slot(input_chars=50_000, max_tokens=40_000):
            slot1_in.set()
            release.wait(timeout=3)

    t = threading.Thread(target=holder)
    try:
        t.start()
        assert slot1_in.wait(timeout=2)
        with cs.chat_slot(input_chars=15_000, max_tokens=16_384):
            avail = cs.available_context_tokens(200_000)
            observed["avail"] = avail
            observed["dyn"] = compute_dynamic_output_limit(65_536, input_tokens=100_000, context_limit=avail)
        release.set()
        t.join(timeout=2)
        assert observed["avail"] <= 145_000
        assert observed["dyn"] < 40_000
    finally:
        release.set()
        cs.set_chat_slots_for_tests(None)


def test_live_slot_growth_holds_back_next_inkling_shard(monkeypatch) -> None:
    from second_brain import chat_slots as cs

    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "80000")
    monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", "170000")
    cs.set_chat_slots_for_tests(3)
    swelled = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    def shard1() -> None:
        with cs.chat_slot(input_chars=10_000, max_tokens=4_096):
            cs.update_current_slot(input_chars=75_000, max_tokens=4_096)
            swelled.set()
            release.wait(timeout=3)

    def shard2() -> None:
        assert swelled.wait(timeout=2)
        with cs.chat_slot(input_chars=15_000, max_tokens=4_096):
            second_entered.set()

    t1 = threading.Thread(target=shard1)
    t2 = threading.Thread(target=shard2)
    try:
        t1.start()
        t2.start()
        assert swelled.wait(timeout=2)
        time.sleep(0.08)
        assert not second_entered.is_set()
        release.set()
        assert second_entered.wait(timeout=2)
        t1.join(timeout=2)
        t2.join(timeout=2)
    finally:
        release.set()
        cs.set_chat_slots_for_tests(None)


def test_reentrant_slot_and_self_rotate_do_not_deadlock() -> None:
    from second_brain import chat_slots as cs

    cs.set_chat_slots_for_tests(1)
    try:
        with cs.chat_slot(input_chars=30_000, max_tokens=8_192):
            with cs.chat_slot(input_chars=40_000, max_tokens=8_192):
                assert cs.active_chat_count() == 1
            with cs.rotate_exclusive():
                assert cs.is_rotating()
            assert cs.active_chat_count() == 1
    finally:
        cs.set_chat_slots_for_tests(None)


def test_inkling_research_shards_throttle_dynamically_by_chars(tmp_path, monkeypatch) -> None:
    from second_brain import chat_slots as cs
    from second_brain.pipelines import curation as cur

    (tmp_path / "Raw").mkdir()
    monkeypatch.setattr(cur.config, "chat_slots", lambda: 3)
    cs.set_chat_slots_for_tests(3)
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def fake_batch(_vault, shard, **_kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.06)
        with lock:
            state["now"] -= 1
        return f"KEEP {shard[0]['rel']} | t | Homelab | -"

    monkeypatch.setattr(cur, "research_curation_batch", fake_batch)
    summaries = [{"rel": f"Raw/c{i:02d}.md", "title": f"t{i}", "chars": 2000} for i in range(25)]
    try:
        monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "80000")
        monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", "170000")
        cur.research_curation_parallel(tmp_path, summaries, executor_model="inkling-2-mini")
        assert state["peak"] >= 2

        state["peak"] = 0
        monkeypatch.setenv("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "12000")
        cur.research_curation_parallel(tmp_path, summaries, executor_model="inkling-2-mini")
        assert state["peak"] == 1
    finally:
        cs.set_chat_slots_for_tests(None)

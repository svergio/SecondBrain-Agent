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

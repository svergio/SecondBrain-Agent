"""Same-model chat parallelism vs exclusive model rotate.

MainW llama-server can serve N concurrent /v1/chat/completions on one loaded model.
Model swaps (rotate / Decisions / inkling) stay exclusive and wait for active chat slots to drain.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

_lock = threading.Lock()
_cond = threading.Condition(_lock)
_rotating = False
_rotate_depth = 0
_active_chats = 0
_slots_override: int | None = None
_vault_lock = threading.Lock()


def _slots_n() -> int:
    if _slots_override is not None:
        return max(1, min(8, int(_slots_override)))
    from . import config

    return config.chat_slots()


def set_chat_slots_for_tests(n: int | None) -> None:
    """Override slot count for unit tests; None clears override."""
    global _slots_override, _active_chats, _rotating, _rotate_depth
    with _cond:
        _slots_override = None if n is None else max(1, min(8, int(n)))
        _active_chats = 0
        _rotating = False
        _rotate_depth = 0
        _cond.notify_all()


def active_chat_count() -> int:
    with _lock:
        return _active_chats


def is_rotating() -> bool:
    with _lock:
        return _rotating


@contextmanager
def chat_slot() -> Iterator[None]:
    """Acquire one same-model chat slot (blocks while rotating or at capacity)."""
    global _active_chats
    n = _slots_n()
    with _cond:
        while _rotating or _active_chats >= n:
            _cond.wait(timeout=1.0)
        _active_chats += 1
    try:
        yield
    finally:
        with _cond:
            _active_chats = max(0, _active_chats - 1)
            _cond.notify_all()


@contextmanager
def rotate_exclusive() -> Iterator[None]:
    """Block new chats, wait for in-flight chats to finish, then run rotate body.

    Re-entrant: nested rotate (e.g. Decisions batch wrapping rotate_to) keeps the barrier up.
    """
    global _rotating, _rotate_depth
    with _cond:
        _rotate_depth += 1
        _rotating = True
        while _active_chats > 0:
            _cond.wait(timeout=1.0)
    try:
        yield
    finally:
        with _cond:
            _rotate_depth = max(0, _rotate_depth - 1)
            if _rotate_depth == 0:
                _rotating = False
            _cond.notify_all()


@contextmanager
def vault_write_lock() -> Iterator[None]:
    """Serialize vault put + shared state/inventory writes."""
    with _vault_lock:
        yield

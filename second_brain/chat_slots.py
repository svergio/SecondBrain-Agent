from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

_lock = threading.Lock()
_cond = threading.Condition(_lock)
_rotating = False
_rotate_depth = 0
_active_chats = 0
_active_chars = 0
_active_kv_tokens = 0
_slots_override: int | None = None
_vault_lock = threading.Lock()
_local = threading.local()


@dataclass
class _Lease:
    chars: int = 0
    kv_tokens: int = 0
    suspended: bool = False


def _current_lease() -> _Lease | None:
    return getattr(_local, "lease", None)


def estimate_prompt_tokens(chars: int) -> int:
    # Measured on vault telemetry: Qwen ~2.9 chars/tok, Inkling ~2.6 chars/tok (with tool schemas).
    c = max(0, int(chars or 0))
    if c <= 0:
        return 0
    return max(256, (c * 2 + 4) // 5)


def estimate_slot_kv(input_chars: int, max_tokens: int) -> int:
    c = max(0, int(input_chars or 0))
    m = max(0, int(max_tokens or 0))
    if c <= 0 and m <= 0:
        return 0
    return estimate_prompt_tokens(c) + m


def _slots_n() -> int:
    if _slots_override is not None:
        return max(1, min(8, int(_slots_override)))
    from . import config

    return config.chat_slots()


def _budgets() -> tuple[int, int]:
    from . import config

    return config.chat_slot_max_chars(), config.chat_slot_kv_tokens()


def set_chat_slots_for_tests(n: int | None) -> None:
    global _slots_override, _active_chats, _active_chars, _active_kv_tokens, _rotating, _rotate_depth
    with _cond:
        _slots_override = None if n is None else max(1, min(8, int(n)))
        _active_chats = 0
        _active_chars = 0
        _active_kv_tokens = 0
        _rotating = False
        _rotate_depth = 0
        _local.lease = None
        _cond.notify_all()


def active_chat_count() -> int:
    with _lock:
        return _active_chats


def active_slot_chars() -> int:
    with _lock:
        return _active_chars


def active_slot_kv_tokens() -> int:
    with _lock:
        return _active_kv_tokens


def is_rotating() -> bool:
    with _lock:
        return _rotating


def _fits(n: int, chars: int, kv: int, max_chars: int, max_kv: int) -> bool:
    if _rotating or _active_chats >= n:
        return False
    # First task when idle always enters so a single oversized prompt runs solo instead of starving.
    if _active_chats == 0:
        return True
    if max_chars > 0 and (_active_chars >= max_chars or (_active_chars + chars) > max_chars):
        return False
    if max_kv > 0 and (_active_kv_tokens >= max_kv or (_active_kv_tokens + kv) > max_kv):
        return False
    return True


def update_current_slot(*, input_chars: int = 0, max_tokens: int = 0) -> None:
    global _active_chars, _active_kv_tokens
    lease = _current_lease()
    if lease is None:
        return
    new_chars = max(0, int(input_chars or 0))
    new_kv = estimate_slot_kv(new_chars, max_tokens)
    with _cond:
        if not lease.suspended:
            _active_chars = max(0, _active_chars - lease.chars + new_chars)
            _active_kv_tokens = max(0, _active_kv_tokens - lease.kv_tokens + new_kv)
        shrunk = new_chars < lease.chars or new_kv < lease.kv_tokens
        lease.chars = new_chars
        lease.kv_tokens = new_kv
        if shrunk:
            _cond.notify_all()


def available_context_tokens(model_limit: int | None = None) -> int:
    from . import config

    limit = int(model_limit if model_limit is not None else config.headroom_model_limit_default())
    lease = _current_lease()
    own_kv = lease.kv_tokens if (lease is not None and not lease.suspended) else 0
    with _lock:
        other_kv = max(0, _active_kv_tokens - own_kv)
    return max(16_384, limit - other_kv)


@contextmanager
def chat_slot(*, input_chars: int = 0, max_tokens: int = 0) -> Iterator[None]:
    global _active_chats, _active_chars, _active_kv_tokens
    chars = max(0, int(input_chars or 0))
    kv = estimate_slot_kv(chars, max_tokens)
    existing = _current_lease()
    if existing is not None:
        prev_chars, prev_kv = existing.chars, existing.kv_tokens
        if chars > prev_chars or kv > prev_kv:
            update_current_slot(input_chars=max(prev_chars, chars), max_tokens=max_tokens)
        try:
            yield
        finally:
            with _cond:
                if not existing.suspended:
                    _active_chars = max(0, _active_chars - existing.chars + prev_chars)
                    _active_kv_tokens = max(0, _active_kv_tokens - existing.kv_tokens + prev_kv)
                existing.chars = prev_chars
                existing.kv_tokens = prev_kv
                _cond.notify_all()
        return

    lease = _Lease(chars=chars, kv_tokens=kv)
    with _cond:
        while not _fits(_slots_n(), chars, kv, *_budgets()):
            _cond.wait(timeout=1.0)
        _active_chats += 1
        _active_chars += chars
        _active_kv_tokens += kv
    _local.lease = lease
    try:
        yield
    finally:
        _local.lease = None
        with _cond:
            if not lease.suspended:
                _active_chats = max(0, _active_chats - 1)
                _active_chars = max(0, _active_chars - lease.chars)
                _active_kv_tokens = max(0, _active_kv_tokens - lease.kv_tokens)
            _cond.notify_all()


@contextmanager
def rotate_exclusive() -> Iterator[None]:
    global _rotating, _rotate_depth, _active_chats, _active_chars, _active_kv_tokens
    own = _current_lease()
    suspended_here = False
    with _cond:
        if own is not None and not own.suspended:
            own.suspended = True
            suspended_here = True
            _active_chats = max(0, _active_chats - 1)
            _active_chars = max(0, _active_chars - own.chars)
            _active_kv_tokens = max(0, _active_kv_tokens - own.kv_tokens)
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
            if suspended_here and own is not None:
                own.suspended = False
                _active_chats += 1
                _active_chars += own.chars
                _active_kv_tokens += own.kv_tokens
            _cond.notify_all()


@contextmanager
def vault_write_lock() -> Iterator[None]:
    with _vault_lock:
        yield

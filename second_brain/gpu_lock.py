"""Shared locks for second-brain pipelines.

All LLM/VLM jobs hit MainW llama-swap (one heavy job at a time via model_broker).
Mac keeps only vault_rag embeddings (sentence-transformers) — no local chat/VLM weights.
"""

from __future__ import annotations

import os
from pathlib import Path

from .pidlock import PidLock, _pid_alive

MACHINE = ("Wiki", "_machine")

# Deprecated alias: VLM moved to MainW; kept empty so old scripts don't get a separate domain.
MAC_VLM_LOCKS: frozenset[str] = frozenset()

# MainW llama-swap (text + vision + agent; serialize via model_broker)
MAINW_LOCKS: frozenset[str] = frozenset(
    {
        "wiki-write",
        "wiki-search",
        "wiki-audit",
        "wiki-link",
        "thought-write",
        "chat-distill",
        "audio-stt",
        "query",
        "hubs-update",
        "promote",
        "maintain",
        "maintainer",
        "graph-lint",
        "orchestrator",
        "curate-raw",
        "model-broker",
        "vlm-ingest",
    }
)


def machine_dir(vault: Path) -> Path:
    path = vault.joinpath(*MACHINE)
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock_path(vault: Path, name: str) -> Path:
    return machine_dir(vault) / f"{name}.pid"


def _held(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return None
    if pid and _pid_alive(pid):
        return pid
    return None


def _locks_to_check(excluding: str | None) -> tuple[str, ...]:
    if excluding is None:
        return tuple(sorted(MAINW_LOCKS))
    if excluding == "orchestrator":
        return tuple(sorted(MAINW_LOCKS))
    return tuple(n for n in MAINW_LOCKS if n != excluding)


def assert_gpu_free(vault: Path, *, excluding: str | None = None) -> None:
    """Refuse if another MainW job holds a live PID."""
    me = os.getpid()
    for name in _locks_to_check(excluding):
        if excluding and name == excluding:
            continue
        pid = _held(lock_path(vault, name))
        if pid is not None and pid != me:
            raise RuntimeError(f"GPU busy: {name}.pid held by pid={pid}")


def assert_mainw_free(vault: Path, *, excluding: str | None = None) -> None:
    me = os.getpid()
    for name in MAINW_LOCKS:
        if excluding and name == excluding:
            continue
        pid = _held(lock_path(vault, name))
        if pid is not None and pid != me:
            raise RuntimeError(f"MainW busy: {name}.pid held by pid={pid}")


def assert_mac_vlm_free(vault: Path, *, excluding: str | None = None) -> None:
    """Deprecated: VLM is on MainW. Alias of assert_mainw_free for old scripts."""
    del excluding
    assert_mainw_free(vault, excluding="vlm-ingest")


def prune_stale_locks(vault: Path) -> list[str]:
    """Remove .pid files whose process is dead."""
    removed: list[str] = []
    for d in (vault / "Wiki" / "_machine", vault / "Raw" / "_machine"):
        if not d.is_dir():
            continue
        for f in d.glob("*.pid"):
            if _held(f) is not None:
                continue
            if not f.exists():
                continue
            try:
                dead = int(f.read_text(encoding="utf-8").strip() or "0")
            except ValueError:
                dead = 0
            if dead and not _pid_alive(dead):
                f.unlink(missing_ok=True)
                removed.append(f.name)
    return removed


def _wait_until(assert_fn, vault: Path, *, timeout_sec: float, poll_sec: float) -> bool:
    import time

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            assert_fn(vault, excluding=None)
            return True
        except RuntimeError:
            time.sleep(poll_sec)
    return False


def wait_until_gpu_free(
    vault: Path,
    *,
    timeout_sec: float = 7200,
    poll_sec: float = 5.0,
) -> bool:
    """Block until MainW locks are clear."""
    return _wait_until(assert_gpu_free, vault, timeout_sec=timeout_sec, poll_sec=poll_sec)


def wait_until_mainw_free(
    vault: Path,
    *,
    timeout_sec: float = 7200,
    poll_sec: float = 5.0,
) -> bool:
    return _wait_until(assert_mainw_free, vault, timeout_sec=timeout_sec, poll_sec=poll_sec)


def wait_until_mac_vlm_free(
    vault: Path,
    *,
    timeout_sec: float = 7200,
    poll_sec: float = 5.0,
) -> bool:
    """Deprecated alias: VLM shares MainW lock domain."""
    return wait_until_mainw_free(vault, timeout_sec=timeout_sec, poll_sec=poll_sec)


def acquire_gpu(vault: Path, name: str, *, steal: bool = False) -> PidLock:
    assert_gpu_free(vault, excluding=name)
    lock = PidLock(lock_path(vault, name))
    lock.acquire(steal=steal)
    return lock

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def flock_exclusive(path: Path, *, timeout_sec: float = 30.0) -> Iterator[None]:
    """Best-effort exclusive flock around RMW of a vault machine file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        import fcntl
        import time

        deadline = time.time() + max(1.0, float(timeout_sec))
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    logging.warning("flock timeout on %s — proceeding without exclusive lock", path)
                    break
                time.sleep(0.05)
        yield
    finally:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if lock_path.is_file() and lock_path.stat().st_size == 0:
                os.unlink(lock_path)
        except OSError:
            pass

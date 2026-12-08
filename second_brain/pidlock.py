from __future__ import annotations

import atexit
import os
from pathlib import Path


class PidLock:
    """Single-process lock via PID file. Raises RuntimeError if another live process holds it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._held = False

    def acquire(self, *, steal: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                old = int(self.path.read_text(encoding="utf-8").strip() or "0")
            except ValueError:
                old = 0
            if old and _pid_alive(old) and old != os.getpid():
                if not steal:
                    raise RuntimeError(f"Another process holds {self.path} (pid={old})")
                try:
                    os.kill(old, 15)
                except ProcessLookupError:
                    pass
                import time

                time.sleep(1)
                try:
                    os.kill(old, 9)
                except ProcessLookupError:
                    pass
        self.path.write_text(str(os.getpid()) + "\n", encoding="utf-8")
        self._held = True
        atexit.register(self.release)

    def release(self) -> None:
        if not self._held:
            return
        try:
            if self.path.exists():
                cur = int(self.path.read_text(encoding="utf-8").strip() or "0")
                if cur == os.getpid():
                    self.path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        self._held = False

    def __enter__(self) -> PidLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

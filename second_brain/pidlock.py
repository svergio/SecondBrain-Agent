from __future__ import annotations

import atexit
import os
from pathlib import Path


class PidLock:
    """Single-process lock via PID file. Raises RuntimeError if another live process holds it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._held = False
        self._depth = 0

    def acquire(self, *, steal: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        me = os.getpid()
        if self.path.exists():
            try:
                old = int(self.path.read_text(encoding="utf-8").strip() or "0")
            except ValueError:
                old = 0
            if old and _pid_alive(old) and old != me:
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
            elif old == me and self._held:
                self._depth += 1
                return
        tmp = self.path.with_suffix(self.path.suffix + f".{me}.tmp")
        tmp.write_text(str(me) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        if not self._held:
            atexit.register(self.release)
        self._held = True
        self._depth = max(1, self._depth + 1)

    def release(self) -> None:
        if not self._held:
            return
        self._depth = max(0, self._depth - 1)
        if self._depth > 0:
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

from __future__ import annotations

import logging
import signal
from typing import Any

_stop = False
_installed = False


def request_stop(*_args: Any) -> None:
    global _stop
    if not _stop:
        logging.warning("[stop] SIGTERM/SIGINT — finish current unit, then exit")
    _stop = True


def clear_stop() -> None:
    global _stop
    _stop = False


def stop_requested() -> bool:
    return _stop


def install_stop_handlers() -> None:
    global _installed
    if _installed:
        return
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    _installed = True

from __future__ import annotations

import logging
import os
import signal
from typing import Any

_stop = False
_installed = False


class StopRequested(RuntimeError):
    pass


def request_stop(*_args: Any) -> None:
    global _stop
    if _stop:
        # Second signal: the operator does not want to wait for the current unit (a long prefill).
        logging.warning("[stop] second SIGTERM/SIGINT — exit now")
        logging.shutdown()
        os._exit(143)
        return
    logging.warning("[stop] SIGTERM/SIGINT — finish current unit, then exit (send again to exit now)")
    _stop = True


def clear_stop() -> None:
    global _stop
    _stop = False


def stop_requested() -> bool:
    return _stop


def raise_if_stopped(where: str) -> None:
    if _stop:
        raise StopRequested(f"stop requested before {where}")


def install_stop_handlers() -> None:
    global _installed
    if _installed:
        return
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    _installed = True

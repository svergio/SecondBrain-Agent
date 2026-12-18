"""Unload a model whose llama-server slot stopped making progress (wedged prefill/decode).

The client chat timeout is sized for honest long prefills (up to 72 min for the planner), so a slot
that freezes with n_decoded=0 would otherwise burn the whole window. Progress is the tuple
(id_task, n_prompt_tokens_processed, n_decoded); prefill advances it every ubatch, so a long-frozen
tuple on a processing slot means the server is stuck, not slow.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.parse
from typing import Any, Callable

from . import config
from .omlx_models import _get_on_root, fetch_running_models, swap_unload_model

log = logging.getLogger(__name__)


def stuck_after_sec() -> int:
    raw = config.env("SECOND_BRAIN_SLOT_WATCHDOG_SEC") or str(
        config.yaml_get("harness", "slot_watchdog_stuck_sec", default=600) or 0
    )
    try:
        return max(0, int(raw))
    except ValueError:
        return 600


def _slots(model: str) -> list[dict[str, Any]] | None:
    out = _get_on_root(f"/upstream/{urllib.parse.quote(model, safe='')}/slots", timeout=10)
    data = out.get("data") if out.get("ok") else None
    return data if isinstance(data, list) else None


def _progress(slot: dict[str, Any]) -> tuple[Any, ...]:
    nt = slot.get("next_token") or [{}]
    nt = nt[0] if isinstance(nt, list) and nt else nt
    return (
        slot.get("id_task"),
        slot.get("n_prompt_tokens_processed"),
        (nt or {}).get("n_decoded") if isinstance(nt, dict) else None,
    )


class SlotWatchdog:
    def __init__(
        self,
        *,
        stuck_sec: int,
        poll_sec: float = 60.0,
        running: Callable[[], list[str]] | None = None,
        slots: Callable[[str], list[dict[str, Any]] | None] = _slots,
        unload: Callable[[str], dict[str, Any]] = swap_unload_model,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.stuck_sec = stuck_sec
        self.poll_sec = poll_sec
        self._running = running or (lambda: list(fetch_running_models().get("ready") or []))
        self._slots = slots
        self._unload = unload
        self._clock = clock
        self._seen: dict[tuple[str, Any], tuple[tuple[Any, ...], float]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check_once(self) -> list[str]:
        now = self._clock()
        unloaded: list[str] = []
        live: set[tuple[str, Any]] = set()
        for model in self._running():
            stuck_slot = None
            slots = self._slots(model)
            if slots is None:
                # /slots is served by the main loop, so a spilled model crawling through one batch
                # cannot answer; keep the last-seen progress clocks instead of treating it as idle.
                for key, (prog, since) in self._seen.items():
                    if key[0] != model:
                        continue
                    live.add(key)
                    if now - since >= self.stuck_sec:
                        stuck_slot = (key[1], prog, int(now - since))
                slots = []
            for slot in slots:
                if not slot.get("is_processing"):
                    continue
                key = (model, slot.get("id"))
                live.add(key)
                prog = _progress(slot)
                prev = self._seen.get(key)
                if prev is None or prev[0] != prog:
                    self._seen[key] = (prog, now)
                elif now - prev[1] >= self.stuck_sec:
                    stuck_slot = (slot.get("id"), prog, int(now - prev[1]))
            if stuck_slot is None:
                continue
            log.warning(
                "[slot-watchdog] unload %s: slot=%s frozen %ss progress=%s",
                model,
                stuck_slot[0],
                stuck_slot[2],
                stuck_slot[1],
            )
            res = self._unload(model)
            try:
                from .mainw_forensics import log_event

                log_event("slot_watchdog_unload", model=model, slot=stuck_slot[0], frozen_sec=stuck_slot[2], ok=res.get("ok"))
            except Exception:  # noqa: BLE001
                pass
            for key in [k for k in self._seen if k[0] == model]:
                self._seen.pop(key, None)
            unloaded.append(model)
        for key in [k for k in self._seen if k not in live]:
            self._seen.pop(key, None)
        return unloaded

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_sec):
            try:
                self.check_once()
            except Exception as exc:  # noqa: BLE001
                log.debug("[slot-watchdog] poll failed: %s", exc)

    def start(self) -> "SlotWatchdog":
        self._thread = threading.Thread(target=self._loop, name="slot-watchdog", daemon=True)
        self._thread.start()
        log.info("[slot-watchdog] started stuck_sec=%s poll_sec=%s", self.stuck_sec, self.poll_sec)
        return self

    def stop(self) -> None:
        self._stop.set()


def start_slot_watchdog() -> SlotWatchdog | None:
    sec = stuck_after_sec()
    if sec <= 0:
        return None
    return SlotWatchdog(stuck_sec=sec).start()

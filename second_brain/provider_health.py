"""Provider / internet outage detection and dormant wait for hybrid loops."""

from __future__ import annotations

import logging
import socket
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable
from urllib.parse import urlparse

from . import config
from .omlx_models import fetch_running_models, list_available_models
from .stop_flag import stop_requested

log = logging.getLogger(__name__)

OUTAGE_OK = "ok"
OUTAGE_INTERNET_DOWN = "internet_down"
OUTAGE_MODELS_UNREACHABLE = "models_unreachable"


def _probe_one_url(url: str, timeout: float = 2.5) -> dict[str, Any]:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    started = time.monotonic()
    try:
        if host and parsed.scheme in {"http", "https"}:
            # TCP reachability first (fast fail on no net)
            with socket.create_connection((host, port), timeout=min(timeout, 2.0)):
                pass
        req = urllib.request.Request(url, method="HEAD" if "api.github.com" in url else "GET")
        req.add_header("User-Agent", "second-brain-provider-health/1.0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 200) or 200)
            ok = 200 <= code < 500
            return {
                "url": url,
                "ok": ok,
                "code": code,
                "ms": int((time.monotonic() - started) * 1000),
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "url": url,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "ms": int((time.monotonic() - started) * 1000),
        }


def probe_public_internet(*, timeout: float = 2.5, max_workers: int = 5) -> dict[str, Any]:
    hosts = config.connectivity_probes()
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(hosts) or 1))) as pool:
        futs = {pool.submit(_probe_one_url, u, timeout): u for u in hosts}
        for fut in as_completed(futs):
            results.append(fut.result())
    hits = sum(1 for r in results if r.get("ok"))
    min_ok = config.outage_net_min_ok()
    return {
        "ok": hits >= min_ok,
        "hits": hits,
        "total": len(hosts),
        "min_ok": min_ok,
        "hosts": results,
    }


def probe_models() -> dict[str, Any]:
    models = list_available_models(retries=1, retry_sleep_sec=0.5)
    running = fetch_running_models()
    ok = bool(models.get("ok")) and bool(running.get("ok"))
    return {
        "ok": ok,
        "models_ok": bool(models.get("ok")),
        "running_ok": bool(running.get("ok")),
        "models_error": models.get("error"),
        "running_error": None if running.get("ok") else running.get("error") or running.get("raw"),
    }


def classify_outage() -> dict[str, Any]:
    """Return reason: ok | internet_down | models_unreachable (+ probe details)."""
    models = probe_models()
    if models.get("ok"):
        return {"reason": OUTAGE_OK, "models": models, "net": None}
    net = probe_public_internet()
    reason = OUTAGE_MODELS_UNREACHABLE if net.get("ok") else OUTAGE_INTERNET_DOWN
    return {"reason": reason, "models": models, "net": net}


def burst_recover_models(*, rounds: int | None = None, sleep_sec: float | None = None) -> bool:
    rounds = int(rounds if rounds is not None else config.outage_burst_rounds())
    sleep_sec = float(sleep_sec if sleep_sec is not None else config.outage_burst_sleep_sec())
    for i in range(max(1, rounds)):
        if stop_requested():
            return False
        models = probe_models()
        if models.get("ok"):
            log.info("[provider-health] MainW recovered after burst round %s", i + 1)
            return True
        log.warning(
            "[provider-health] burst probe=%s/%s models=%s running=%s",
            i + 1,
            rounds,
            "ok" if models.get("models_ok") else models.get("models_error"),
            "ok" if models.get("running_ok") else models.get("running_error"),
        )
        time.sleep(sleep_sec)
    return False


def wait_provider_or_stop(
    *,
    note_blip: Callable[[bool], Any] | None = None,
    dormant_ping_sec: float | None = None,
) -> bool:
    """Burst retries, then dormant rare pings until models+net ok or stop.

    Returns True if provider is usable again; False if stop was requested.
    """
    if burst_recover_models():
        if note_blip:
            note_blip(False)
        return True

    classified = classify_outage()
    reason = classified.get("reason") or OUTAGE_MODELS_UNREACHABLE
    net = classified.get("net") or {}
    log.error(
        "[provider-health] entering dormant reason=%s net=%s/%s",
        reason,
        net.get("hits"),
        net.get("total"),
    )
    if note_blip:
        note_blip(True)

    ping_every = float(dormant_ping_sec if dormant_ping_sec is not None else config.outage_dormant_ping_sec())
    i = 0
    while True:
        if stop_requested():
            log.warning("[provider-health] stop during dormant reason=%s", reason)
            return False
        # sleep in slices so stop_requested is responsive
        slept = 0.0
        slice_sec = min(15.0, ping_every)
        while slept < ping_every:
            if stop_requested():
                return False
            time.sleep(slice_sec)
            slept += slice_sec
        i += 1
        net = probe_public_internet()
        models = probe_models()
        reason = (
            OUTAGE_OK
            if models.get("ok") and net.get("ok")
            else (OUTAGE_MODELS_UNREACHABLE if net.get("ok") else OUTAGE_INTERNET_DOWN)
        )
        log.info(
            "[provider-health] phase=dormant reason=%s ping=%s net=%s/%s models=%s",
            reason,
            i,
            net.get("hits"),
            net.get("total"),
            "ok" if models.get("ok") else "fail",
        )
        if models.get("ok") and net.get("ok"):
            if note_blip:
                note_blip(False)
            log.info("[provider-health] leaving dormant after ping=%s", i)
            return True

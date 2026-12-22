"""Serial orchestrator: canon ladder 0–15, one GPU at a time."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from .. import config
from ..gpu_lock import acquire_gpu
from ..harness import health_status
from ..omlx_models import ensure_bonsai_only
from .chat_clean import run_chat_clean
from .chat_distill import run_chat_distill
from .graph_lint import run_graph_lint
from .hubs import run_hubs_update
from .intake import load_state as load_raw_state
from .intake import run_intake
from .maintain import run_contradict_scan
from .promote import count_promote_queued, run_promote_queued
from .raw_drain import run_raw_drain
from .thought import run_thought_batch
from .vlm_ingest import IMAGE_EXTS, inbox_dir, run_vlm_ingest, stage_screens_to_inbox
from .wiki import load_state as load_wiki_state
from .wiki import run_wiki_extract, run_wiki_write
from .wiki_audit import run_wiki_audit
from .wiki_link import run_wiki_link
from .wiki_search import run_wiki_search
from ..source_kind import remaining_reference_count


def _raw_drain_with_force(vault: Path) -> dict[str, Any]:
    """Delete eligible flat Raw bots; force cleaned leftovers stuck on intake_pending."""
    first = run_raw_drain(vault, dry_run=False, force=False)
    remaining = list(first.get("remaining_flat") or [])
    if not remaining:
        first["force_pass"] = {"skipped": True, "reason": "flat_gone"}
        return first
    second = run_raw_drain(vault, dry_run=False, force=True)
    return {
        "ok": bool(second.get("ok", True)),
        "pass1": {
            "deleted_count": first.get("deleted_count"),
            "quarantined_count": first.get("quarantined_count"),
        },
        "pass2_force": {
            "deleted_count": second.get("deleted_count"),
            "quarantined_count": second.get("quarantined_count"),
        },
        "deleted_count": int(first.get("deleted_count") or 0)
        + int(second.get("deleted_count") or 0),
        "remaining_flat": second.get("remaining_flat") or [],
        "remaining_count": len(second.get("remaining_flat") or []),
        "cursor_present": second.get("cursor_present"),
        "acceptance": second.get("acceptance") or {},
    }


def _step(name: str, fn) -> dict[str, Any]:
    try:
        out = fn()
        if isinstance(out, dict):
            return out
        return {"ok": True, "result": out}
    except Exception as exc:  # noqa: BLE001
        logging.exception("orchestrate step %s failed", name)
        return {"ok": False, "error": str(exc)}


def status_snapshot(vault: Path) -> dict[str, Any]:
    health = health_status()
    raw = load_raw_state(vault)
    wiki = load_wiki_state(vault)
    drain_preview = run_raw_drain(vault, dry_run=True, force=False)
    return {
        "ok": True,
        "searx": "ok" if health.get("searxng_ok") else "DOWN",
        "omlx": health.get("omlx"),
        "raw_stats": raw.get("stats"),
        "wiki_stats": wiki.get("stats"),
        "promote_queued": count_promote_queued(vault),
        "raw_remaining_flat": len(drain_preview.get("remaining_flat") or []),
        "raw_remaining_refs": remaining_reference_count(vault),
        "raw_drain_eligible": int(drain_preview.get("deleted_count") or 0),
        "raw_acceptance": drain_preview.get("acceptance") or {},
    }


def run_orchestrate(
    vault: Path,
    *,
    model: str,
    once: bool = True,
    loop: bool = False,
    sleep_seconds: int = 120,
    max_items: int = 5,
    max_files: int = 3,
    hubs_apply: bool = False,
    promote_max: int = 3,
    extract_model: str = "",
) -> dict[str, Any]:
    """Canon ladder:

    0 ensure_bonsai_only (skip when MainW llama-swap)
    1 vlm_ingest (MainW qwen25-vl-7b + qwen4-35b-iq2 validate)
    2 chat_clean (export dumps → cleaned; no GPU)
    3 chat_distill (MainW text → knowledge cards)
    4 intake (MainW)
    5 thought_batch (MainW)
    6 raw_drain (delete flat Raw/{bot}-*.md; keep cursor/_machine)
    7 wiki_search
    8 wiki_extract
    9 wiki_write
    10 wiki_link
    11 wiki_audit
    12 graph_lint --enqueue
    13 hubs_update (--apply if hubs_apply)
    14 contradict_scan
    15 promote_queued (kind:promote only)
    16 status
    """
    del once  # once == not loop; kept for API compat
    # max_files=0 means uncapped (full vault). Positive N caps batch size.
    file_cap = max_files if max_files and max_files > 0 else 0
    item_cap = max_items if max_items and max_items > 0 else 5
    agent = (model or config.agent_model()).strip()
    extract = (extract_model or config.extract_model()).strip()
    cycles = 0
    results: list[dict[str, Any]] = []
    while True:
        cycle: dict[str, Any] = {
            "steps": {},
            "model_agent": agent,
            "model_extract": extract,
        }

        # 2) deterministic clean — no GPU
        cycle["steps"]["chat_clean"] = _step(
            "chat_clean",
            lambda: run_chat_clean(vault, max_files=file_cap),
        )

        # 1) VLM first on MainW (qwen25-vl-7b; serialized with other MainW jobs)
        cycle["steps"]["vlm_stage"] = _step(
            "vlm_stage",
            lambda: stage_screens_to_inbox(vault),
        )
        inbox = inbox_dir(vault)
        imgs = [
            p
            for p in inbox.iterdir()
            if inbox.is_dir() and p.is_file() and p.suffix.lower() in IMAGE_EXTS
        ] if inbox.is_dir() else []
        if imgs:
            cycle["steps"]["vlm"] = _step(
                "vlm",
                lambda: run_vlm_ingest(
                    vault, inbox, max_items=min(max(item_cap, 20), len(imgs))
                ),
            )
        else:
            cycle["steps"]["vlm"] = {"skipped": True, "reason": "no_images"}

        # 3) distill on MainW — short ctx (extract alias)
        cycle["steps"]["chat_distill"] = _step(
            "chat_distill",
            lambda: run_chat_distill(
                vault,
                model=extract,
                max_files=file_cap,
                max_tokens=1600,
            ),
        )

        lock = acquire_gpu(vault, "orchestrator")
        try:
            # 0) only bonsai (no-op when SECOND_BRAIN_SKIP_OMLX_LOAD=1)
            cycle["steps"]["ensure_model"] = _step(
                "ensure_model", lambda: ensure_bonsai_only(keep=extract)
            )

            health = health_status()
            searx_ok = bool(health.get("searxng_ok"))
            cycle["searx_ok"] = searx_ok

            # 4) intake — tools/RAG ctx
            cycle["steps"]["intake"] = _step(
                "intake",
                lambda: run_intake(
                    vault,
                    model=extract,
                    max_files=file_cap,
                    max_steps=8,
                    loop=False,
                ),
            )
            # 5) thought
            cycle["steps"]["thought_batch"] = _step(
                "thought_batch",
                lambda: run_thought_batch(
                    vault, model=extract, max_items=item_cap, max_tokens=1800, pause_ms=200
                ),
            )

            # 6) raw-drain — acceptance: flat bots gone (cursor kept)
            cycle["steps"]["raw_drain"] = _step(
                "raw_drain",
                lambda: _raw_drain_with_force(vault),
            )
            drain = cycle["steps"]["raw_drain"]
            cycle["raw_remaining_flat"] = (
                len(drain.get("remaining_flat") or [])
                if isinstance(drain, dict)
                else -1
            )
            logging.info(
                "orchestrate raw_drain deleted=%s remaining_flat=%s acceptance=%s",
                drain.get("deleted_count") if isinstance(drain, dict) else None,
                cycle["raw_remaining_flat"],
                (drain.get("acceptance") if isinstance(drain, dict) else None),
            )

            # 7–9 wiki gather/write (SearX gated); 10 link always; 11 audit with wiki
            if searx_ok:
                cycle["steps"]["wiki_search"] = _step(
                    "wiki_search",
                    lambda: run_wiki_search(
                        vault, model=extract, max_files=file_cap if file_cap else 0
                    ),
                )
                cycle["steps"]["wiki_extract"] = _step(
                    "wiki_extract",
                    lambda: run_wiki_extract(vault, model=extract, max_files=file_cap),
                )
                cycle["steps"]["wiki_write"] = _step(
                    "wiki_write",
                    lambda: run_wiki_write(
                        vault, model=extract, max_items=item_cap, loop=False
                    ),
                )
            else:
                cycle["steps"]["wiki"] = {"skipped": True, "reason": "SEARCH_DOWN"}

            cycle["steps"]["wiki_link"] = _step(
                "wiki_link",
                lambda: run_wiki_link(vault, max_files=file_cap if file_cap else 0),
            )

            if searx_ok:
                cycle["steps"]["wiki_audit"] = _step(
                    "wiki_audit",
                    lambda: run_wiki_audit(
                        vault,
                        model=config.coder_audit_model(),
                        max_items=item_cap,
                        dry_run=False,
                        only_empty_web=True,
                        loop=False,
                    ),
                )
            else:
                cycle["steps"]["wiki_audit"] = {"skipped": True, "reason": "SEARCH_DOWN"}

            cycle["steps"]["graph_lint"] = _step(
                "graph_lint",
                lambda: run_graph_lint(vault, enqueue=True),
            )
            cycle["steps"]["hubs"] = _step(
                "hubs",
                lambda: run_hubs_update(vault, apply=hubs_apply),
            )
            cycle["steps"]["contradict"] = _step(
                "contradict",
                lambda: run_contradict_scan(vault, max_pairs=20),
            )
            cycle["steps"]["promote"] = _step(
                "promote",
                lambda: run_promote_queued(vault, max_items=promote_max),
            )
            cycle["steps"]["status"] = _step("status", lambda: status_snapshot(vault))
        finally:
            lock.release()

        cycles += 1
        results.append(cycle)
        logging.info("orchestrate cycle=%s searx=%s", cycles, cycle.get("searx_ok"))
        if not loop:
            break
        time.sleep(max(5, sleep_seconds))
    return {"ok": True, "cycles": cycles, "results": results}


def run_evolve(
    vault: Path,
    *,
    model: str,
    sleep_seconds: int = 600,
    max_items: int = 3,
) -> dict[str, Any]:
    return run_orchestrate(
        vault,
        model=model,
        once=False,
        loop=True,
        sleep_seconds=sleep_seconds,
        max_items=max_items,
        hubs_apply=False,
    )

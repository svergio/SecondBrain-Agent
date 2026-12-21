"""Model-affinity mini-broker for MainW llama-swap.

Rule (hard): ONE model phase at a time, then rotate.
  1) enqueue + drain ALL jobs for model A while A stays in VRAM
  2) rotate_to(B) once (GET /running + cooldown) — only when A's queue is empty
  3) drain ALL jobs for B
Never interleave A/B mid-batch. Never thrash three models inside one handler.
"""

from __future__ import annotations

import gc
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage

from . import config
from .agent_session import gc_agent_sessions
from .chat_slots import rotate_exclusive
from .gpu_lock import acquire_gpu
from .llm import extract_message_text, make_chat_openai
from .llm_usage import configure_usage_log
from .mainw_forensics import (
    begin_request,
    end_request,
    log_event,
    restore_call_context,
    set_call_context,
    snapshot_call_context,
)
from .omlx_models import fetch_running_models, list_available_models, model_is_ready, swap_unload_model
from .revisions import gc_snapshots
from .stop_flag import raise_if_stopped, stop_requested

DEFAULT_SWAP_COOLDOWN_SEC = 8.0
HEAVY_SWAP_COOLDOWN_SEC = 20.0
HEAVY_SWAP_COOLDOWN_MAX_SEC = 120.0
ROTATE_WINDOW_SEC = 3600.0
DEFAULT_BACKOFFS = (2.0, 4.0, 8.0, 15.0)
DEFAULT_WARMUP_TOTAL_TIMEOUT_SEC = 90.0


def _heavy_models() -> frozenset[str]:
    return config.heavy_models()


def _is_decision_classifier(model: str) -> bool:
    """True for /v1/systemone-only slots (Nemotron Decision; legacy openjev aliases)."""
    mid = (model or "").strip().casefold()
    if not mid:
        return False
    try:
        jev = (config.decisions_model() or "").strip().casefold()
        if jev and (mid == jev or jev in mid or mid in jev):
            return True
    except Exception:  # noqa: BLE001
        pass
    if mid in {"jev", "decision", "openjev", "openjev-2", "nemotron", "nemotron-decision"}:
        return True
    return any(n in mid for n in ("nemotron", "openjev", "decision-8b"))


def _warmup_decision_classifier(model: str) -> None:
    """Ping /v1/systemone — chat/completions returns 501 on decision-only GGUFs."""
    from . import decisions_client

    with decisions_client.allowing_vram_swap():
        out = decisions_client.ask_many(
            "warmup",
            {
                "ping": {
                    "type": "choice",
                    "instructions": "Classifier ready?",
                    "criteria": {"yes": "ready", "no": "not ready"},
                }
            },
            allow_swap=True,
        )
    if out.get("disabled"):
        raise RuntimeError("decision warmup disabled")
    if out.get("skipped"):
        raise RuntimeError(f"decision warmup skipped: {out.get('skipped')}")
    if out.get("error"):
        raise RuntimeError(str(out.get("error")))


def _looks_like_ngrok_offline(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "err_ngrok_3200" in msg or "ngrok-error-code" in msg:
        return True
    if "endpoint" in msg and "offline" in msg:
        return True
    # langchain/openai often wraps ngrok HTML 404 as generic Error code: 404
    if "error code: 404" in msg and "ngrok" in (config.api_base() or "").lower():
        return True
    return False


def broker_queue_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "model-broker-queue.json"


def _now() -> float:
    return time.time()


def _empty_state() -> dict[str, Any]:
    return {
        "version": 1,
        "active_model": None,
        "queues": {},
        "updated_at": None,
    }


class ModelBroker:
    def __init__(
        self,
        vault: Path,
        *,
        swap_cooldown_sec: float = DEFAULT_SWAP_COOLDOWN_SEC,
        backoffs: tuple[float, ...] = DEFAULT_BACKOFFS,
        persist: bool = True,
    ) -> None:
        self.vault = vault
        self.swap_cooldown_sec = float(swap_cooldown_sec)
        self.backoffs = tuple(backoffs) or DEFAULT_BACKOFFS
        self.persist = persist
        self._queue_corrupt = False
        self._state = self._load()
        self._rotate_times: list[float] = list(self._state.get("rotate_times") or [])
        self._blip_streak = int(self._state.get("blip_streak") or 0)
        configure_usage_log(vault)

    def _prune_rotate_times(self) -> None:
        cutoff = _now() - ROTATE_WINDOW_SEC
        self._rotate_times = [t for t in self._rotate_times if t >= cutoff]
        self._state["rotate_times"] = self._rotate_times[-64:]

    def dynamic_cooldown_sec(self, *, heavy: bool) -> float:
        """Escalate cooldown as rotates pile up in the last hour (VRAM thrash guard)."""
        self._prune_rotate_times()
        n = len(self._rotate_times)
        base = HEAVY_SWAP_COOLDOWN_SEC if heavy else self.swap_cooldown_sec
        # 0–2: base; 3–5: ×1.5; 6–9: ×2; 10+: ×3 (capped)
        if n >= 10:
            mult = 3.0
        elif n >= 6:
            mult = 2.0
        elif n >= 3:
            mult = 1.5
        else:
            mult = 1.0
        blip_bonus = min(60.0, float(self._blip_streak) * 15.0)
        cool = min(HEAVY_SWAP_COOLDOWN_MAX_SEC, base * mult + blip_bonus)
        return max(base, cool)

    def note_rotate(self) -> None:
        self._prune_rotate_times()
        self._rotate_times.append(_now())
        self._state["rotate_times"] = self._rotate_times[-64:]
        self._save()

    def note_blip(self, *, hit: bool) -> int:
        """Track consecutive MainW/ngrok blips. Returns current streak."""
        if hit:
            self._blip_streak += 1
        else:
            self._blip_streak = 0
        self._state["blip_streak"] = self._blip_streak
        self._save()
        return self._blip_streak

    def gc_queues(self) -> dict[str, int]:
        """Drop failed/stale queue jobs so rotate is not blocked by garbage."""
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        cleared: dict[str, int] = {}
        for mid, jobs in list(queues.items()):
            keep: list[dict[str, Any]] = []
            dropped = 0
            for job in jobs or []:
                status = str(job.get("status") or "queued")
                if status in {"failed", "deferred_stop", "done"}:
                    dropped += 1
                    continue
                age = _now() - float(job.get("enqueued_at") or _now())
                if age > 7200:
                    dropped += 1
                    continue
                keep.append(job)
            if dropped:
                cleared[mid] = dropped
            queues[mid] = keep
        self._save()
        if cleared:
            logging.info("[model-broker] gc_queues dropped=%s", cleared)
        return cleared

    def drop_orphaned_jobs(self) -> dict[str, int]:
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        dropped = {mid: len(jobs) for mid, jobs in queues.items() if jobs}
        if dropped:
            for mid in dropped:
                queues[mid] = []
            self._save()
            logging.warning("[model-broker] dropped orphaned jobs from previous run %s", dropped)
        return dropped

    def gc_shared_context(self) -> dict[str, Any]:
        """Phase-boundary GC: queues, sessions, todos, revision snapshots, then gc.collect()."""
        from .tools import gc_agent_todos

        queues = self.gc_queues()
        sessions = gc_agent_sessions(self.vault)
        todos = gc_agent_todos(self.vault)
        snaps = gc_snapshots(self.vault, keep_per_note=5)
        collected = gc.collect()
        out = {
            "queues": queues,
            "sessions": sessions,
            "todos": todos,
            "snapshots": snaps,
            "py_collected": collected,
        }
        logging.info("[model-broker] gc_shared_context %s", out)
        return out

    def gc_vram(self, keep: str) -> dict[str, Any]:
        """Unload every ready model except keep (llama-swap GC before heavy rotate)."""
        keep_id = (keep or "").strip()
        running = fetch_running_models()
        ready = list(running.get("ready") or []) if running.get("ok") else []
        unloaded: list[str] = []
        errors: list[str] = []
        for mid in ready:
            if not mid or mid == keep_id or keep_id in mid or mid in keep_id:
                continue
            out = swap_unload_model(mid)
            if out.get("ok"):
                unloaded.append(mid)
                logging.info("[model-broker] gc_vram unload %s", mid)
                time.sleep(2.0)
            else:
                errors.append(f"{mid}:{out.get('error') or out}")
        return {"ok": True, "keep": keep_id, "unloaded": unloaded, "errors": errors, "was_ready": ready}

    def _load(self) -> dict[str, Any]:
        path = broker_queue_path(self.vault)
        if not path.exists():
            return _empty_state()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("broker queue root must be object")
            data.setdefault("version", 1)
            data.setdefault("queues", {})
            self._queue_corrupt = False
            return data
        except Exception as exc:  # noqa: BLE001
            logging.error(
                "[model-broker] queue parse failed (%s) — refuse empty overwrite of %s",
                exc,
                path,
            )
            self._queue_corrupt = True
            prev = getattr(self, "_state", None)
            if isinstance(prev, dict) and (prev.get("queues") or prev.get("active_model")):
                return prev
            return _empty_state()

    def _save(self) -> None:
        if not self.persist:
            return
        if getattr(self, "_queue_corrupt", False):
            logging.error("[model-broker] save skipped — queue file marked corrupt")
            return
        path = broker_queue_path(self.vault)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def enqueue(self, model: str, stage: str, payload: dict[str, Any]) -> str:
        mid = (model or "").strip()
        if not mid:
            raise ValueError("model required")
        job_id = uuid.uuid4().hex[:12]
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        queues.setdefault(mid, []).append(
            {
                "id": job_id,
                "stage": stage,
                "payload": payload,
                "enqueued_at": _now(),
                "status": "queued",
            }
        )
        self._save()
        return job_id

    def queue_size(self, model: str) -> int:
        return len((self._state.get("queues") or {}).get((model or "").strip()) or [])

    def peek_queue(self, model: str) -> list[dict[str, Any]]:
        return list((self._state.get("queues") or {}).get((model or "").strip()) or [])

    def clear_model_queue(self, model: str) -> int:
        mid = (model or "").strip()
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        n = len(queues.get(mid) or [])
        queues[mid] = []
        self._save()
        return n

    def drop_stages(self, model: str, stages: set[str] | frozenset[str]) -> int:
        mid = (model or "").strip()
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        jobs = list(queues.get(mid) or [])
        kept = [j for j in jobs if str(j.get("stage") or "") not in stages]
        dropped = len(jobs) - len(kept)
        if dropped:
            queues[mid] = kept
            self._save()
            logging.warning("[model-broker] drop stale jobs model=%s stages=%s n=%s", mid, sorted(stages), dropped)
        return dropped

    def stash_model_queue(self, model: str) -> list[dict[str, Any]]:
        """Detach queued jobs so PHASE0 (e.g. Decisions) can rotate; caller must restore."""
        mid = (model or "").strip()
        if not mid:
            return []
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        stashed = list(queues.get(mid) or [])
        if stashed:
            queues[mid] = []
            self._save()
            logging.info("[model-broker] stash_model_queue model=%s n=%s", mid, len(stashed))
        return stashed

    def restore_model_queue(self, model: str, jobs: list[dict[str, Any]]) -> int:
        mid = (model or "").strip()
        if not mid or not jobs:
            return 0
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        existing = list(queues.get(mid) or [])
        # Prefer original order: stashed first, then anything enqueued meanwhile.
        queues[mid] = [*jobs, *existing]
        self._save()
        logging.info("[model-broker] restore_model_queue model=%s restored=%s total=%s", mid, len(jobs), len(queues[mid]))
        return len(jobs)

    def pending_by_model(self) -> dict[str, int]:
        queues: dict[str, list[dict[str, Any]]] = self._state.get("queues") or {}
        return {m: len(jobs or []) for m, jobs in queues.items() if jobs}

    def assert_phase_queue_clear(self, model: str | None = None) -> None:
        """Before rotate: previous phase queue must be empty (failed leftovers cleared)."""
        mid = (model or str(self._state.get("active_model") or "")).strip()
        pending = self.pending_by_model()
        if mid and pending.get(mid):
            raise RuntimeError(
                f"Refuse rotate: model `{mid}` still has {pending[mid]} queued jobs. "
                "Drain/clear phase first."
            )
        # Other models may hold NEXT phase jobs — that is OK. Active phase must be clear.
        if mid and pending.get(mid, 0) == 0:
            return

    def rotate_to(
        self,
        target_model: str,
        *,
        lock_name: str = "model-broker",
        skip_lock: bool = False,
        clear_failed_active: bool = True,
        allow_mid_batch: bool = False,
    ) -> dict[str, Any]:
        """Phase boundary: finish model A, then ONE swap to model B.

        Checks GET /v1/models + GET /running. No chat if target already ready.
        Refuses if active model still has queued work — unless allow_mid_batch
        (temporary qwen→inkling delegate while synthesize-note jobs remain queued).
        """
        target = (target_model or "").strip()
        if not target:
            raise ValueError("target_model required")
        raise_if_stopped(f"rotate to {target}")
        current = str(self._state.get("active_model") or "").strip()

        if current and current != target and not allow_mid_batch:
            if clear_failed_active and self.queue_size(current):
                # Only auto-clear jobs already marked failed; never drop queued work silently
                queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
                kept = [j for j in (queues.get(current) or []) if j.get("status") != "failed"]
                if kept:
                    raise RuntimeError(
                        f"Refuse rotate {current} -> {target}: {len(kept)} jobs still queued on {current}. "
                        "Drain phase A completely first."
                    )
                queues[current] = []
                self._save()
            else:
                self.assert_phase_queue_clear(current)

        if current and current != target:
            try:
                self.gc_shared_context()
            except Exception as exc:  # noqa: BLE001
                logging.warning("[model-broker] gc_shared_context failed: %s", exc)

        # Mid-batch delegate skips phase-boundary queue checks; still allow_swap for VRAM.
        # Drain in-flight same-model chats before any VRAM swap.
        with rotate_exclusive():
            return self.switch_active_model(
                target,
                lock_name=lock_name,
                skip_lock=skip_lock,
                allow_swap=True,
                require_phase_boundary=not allow_mid_batch,
            )

    def switch_active_model(
        self,
        target_model: str,
        *,
        lock_name: str = "model-broker",
        skip_lock: bool = False,
        allow_swap: bool = False,
        require_phase_boundary: bool = False,
    ) -> dict[str, Any]:
        """Bind VRAM to one model. Prefer GET /running — never chat-ping if already loaded.

        allow_swap: required when another model is already in VRAM (phase rotate).
        Prefer rotate_to() at phase boundaries instead of calling this with allow_swap=True ad-hoc.
        """
        target = (target_model or "").strip()
        if not target:
            raise ValueError("target_model required")
        current = str(self._state.get("active_model") or "").strip()

        available = list_available_models()
        if not available.get("ok"):
            raise RuntimeError(
                f"MainW unreachable (GET /v1/models failed): {available.get('error')}. "
                "No model switch, no chat."
            )
        avail_ids = set(available.get("ids") or [])
        if avail_ids and target not in avail_ids and not any(target in a or a in target for a in avail_ids):
            raise RuntimeError(
                f"Model `{target}` not in GET /v1/models ({sorted(avail_ids)}). Refusing load."
            )

        status = model_is_ready(target)
        if not status.get("ok"):
            running = status.get("running") or {}
            raise RuntimeError(
                f"GET /running failed — cannot safely use {target}: "
                f"{running.get('error') or status}"
            )

        loaded = list(status.get("loaded") or [])
        others = [m for m in (status.get("others") or []) if m != target]

        if status.get("ready"):
            self._state["active_model"] = target
            self._save()
            logging.info(
                "[model-broker] phase stay/hit VRAM model=%s loaded=%s (no chat)",
                target,
                loaded,
            )
            return {
                "ok": True,
                "switched": False,
                "model": target,
                "attempts": 0,
                "via": "running",
                "loaded": loaded,
            }

        needs_swap = bool(others) or (bool(current) and current != target)
        if needs_swap and not allow_swap:
            raise RuntimeError(
                f"Refuse VRAM swap: want `{target}` but loaded={loaded} active={current or '-'}. "
                "Use rotate_to() at phase boundary (drain A → rotate → drain B)."
            )

        if current == target and not others:
            return {"ok": True, "switched": False, "model": target, "attempts": 0, "via": "broker-state"}

        lock = None if skip_lock else acquire_gpu(self.vault, lock_name, steal=False)
        attempts = 0
        last_err = ""
        swap_req: str | None = None
        saved_ctx = snapshot_call_context()
        try:
            if needs_swap:
                from_id = others[0] if others else current
                heavy_set = _heavy_models()
                heavy = from_id in heavy_set and target in heavy_set
                self.gc_queues()
                gc = self.gc_vram(target)
                cooldown = self.dynamic_cooldown_sec(heavy=heavy or bool(gc.get("unloaded")))
                logging.info(
                    "[model-broker] ROTATE %.1fs %s -> %s (phase_boundary=%s loaded=%s rotates_1h=%d blip_streak=%d gc_unloaded=%s)",
                    cooldown,
                    from_id or "-",
                    target,
                    require_phase_boundary,
                    loaded,
                    len(self._rotate_times),
                    self._blip_streak,
                    gc.get("unloaded") or [],
                )
                swap_req = begin_request(
                    kind="vram_rotate",
                    model=target,
                    phase="rotate_to",
                    command="rotate_to",
                    max_tokens=None,
                    prompts=[f"ROTATE {from_id or '-'} -> {target}"],
                    extra={
                        "from": from_id,
                        "to": target,
                        "cooldown_sec": cooldown,
                        "gc_unloaded": gc.get("unloaded") or [],
                        "loaded_before": loaded,
                        "heavy": heavy,
                        "rotates_1h": len(self._rotate_times),
                    },
                )
                log_event(
                    "vram_rotate_start",
                    from_model=from_id,
                    to_model=target,
                    cooldown_sec=cooldown,
                    gc_unloaded=gc.get("unloaded") or [],
                    req_id=swap_req,
                )
                time.sleep(cooldown)
                self.note_rotate()
            elif not status.get("ready"):
                logging.info("[model-broker] cold load into empty VRAM -> %s", target)
                self.gc_queues()

            set_call_context(phase="broker-warmup", command="rotate_to")
            decision_slot = _is_decision_classifier(target)
            llm = None
            if not decision_slot:
                llm = make_chat_openai(
                    target,
                    thinking=False,
                    temperature=0,
                    max_tokens=4,
                    timeout=90,
                    max_retries=0,
                )
            deadline = _now() + DEFAULT_WARMUP_TOTAL_TIMEOUT_SEC
            delay_sequence = (0.0, *self.backoffs[:3])
            for delay in delay_sequence:
                if _now() >= deadline:
                    break
                attempts += 1
                if delay > 0:
                    time.sleep(delay)
                again = model_is_ready(target)
                if again.get("ok") and again.get("ready"):
                    self._state["active_model"] = target
                    self._save()
                    end_request(swap_req, ok=True, extra={"via": "running-after-wait"})
                    swap_req = None
                    return {
                        "ok": True,
                        "switched": True,
                        "model": target,
                        "from": current or (others[0] if others else None),
                        "attempts": attempts,
                        "via": "running-after-wait",
                        "loaded": again.get("loaded") or [],
                    }
                try:
                    if decision_slot:
                        _warmup_decision_classifier(target)
                        via = "systemone"
                    else:
                        assert llm is not None
                        resp = llm.invoke([HumanMessage(content="ping")])
                        _ = extract_message_text(
                            resp, model=target, phase="broker-warmup", command="rotate_to"
                        )
                        via = "chat"
                    self._state["active_model"] = target
                    self._save()
                    logging.info(
                        "[model-broker] active_model=%s (from=%s attempts=%d via=%s)",
                        target,
                        current or (others[0] if others else "-"),
                        attempts,
                        via,
                    )
                    end_request(swap_req, ok=True, extra={"via": via})
                    swap_req = None
                    return {
                        "ok": True,
                        "switched": True,
                        "model": target,
                        "from": current or (others[0] if others else None),
                        "attempts": attempts,
                        "via": via,
                    }
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    logging.warning(
                        "[model-broker] warmup failed model=%s attempt=%d: %s",
                        target,
                        attempts,
                        exc,
                    )
                    # Chat ping on a decision-only GGUF → switch to systemone.
                    if (not decision_slot) and (
                        "systemone" in last_err.lower()
                        or "decision model" in last_err.lower()
                        or "501" in last_err
                    ):
                        decision_slot = True
                        llm = None
                        continue
                    if _looks_like_ngrok_offline(exc):
                        end_request(swap_req, ok=False, error=last_err)
                        swap_req = None
                        raise RuntimeError(
                            f"MainW ngrok offline while switching to {target}. "
                            f"Do not retry. last={last_err}"
                        ) from exc
                    if any(code in last_err for code in ("500", "502", "503")):
                        if attempts >= 2:
                            end_request(swap_req, ok=False, error=last_err)
                            swap_req = None
                            raise RuntimeError(
                                f"MainW wedged during swap to {target} (repeated 5xx). "
                                f"Aborting. last={last_err}"
                            ) from exc
                        continue
                    if attempts >= 2:
                        break

            end_request(swap_req, ok=False, error=last_err or "switch_failed")
            swap_req = None
            raise RuntimeError(
                f"model-broker switch to {target} failed after {attempts} attempts: {last_err}"
            )
        finally:
            restore_call_context(saved_ctx)
            if swap_req:
                end_request(swap_req, ok=False, error=last_err or "rotate_aborted")
            if lock is not None:
                lock.release()

    def run_on_model(
        self,
        model: str,
        fn: Callable[[], Any],
        *,
        lock_name: str = "model-broker",
        ensure_switch: bool = True,
        skip_lock: bool = False,
        allow_swap: bool | None = None,
    ) -> Any:
        """Run fn on one model. ensure_switch uses rotate_to (phase-safe)."""
        if ensure_switch:
            if allow_swap is False:
                self.switch_active_model(
                    model,
                    lock_name=lock_name,
                    skip_lock=skip_lock,
                    allow_swap=False,
                )
            else:
                self.rotate_to(model, lock_name=lock_name, skip_lock=skip_lock)
        return fn()

    def run_decisions_batch(
        self,
        fn: Callable[[], Any],
        *,
        lock_name: str = "decisions-phase",
        skip_lock: bool = False,
        return_model: str = "",
        allow_mid_batch: bool = False,
        stash_parent_queue: bool = True,
    ) -> Any:
        """Rotate to Decisions slot, run a batch of classifications, optionally rotate back."""
        from . import decisions_client

        mid = config.decisions_model()
        parent = (return_model or str(self._state.get("active_model") or "")).strip()
        if parent and (parent == mid or mid in parent or parent in mid):
            parent = ""
        stashed: list[dict[str, Any]] = []
        if stash_parent_queue and parent and self.queue_size(parent):
            stashed = self.stash_model_queue(parent)
        log_event(
            "decisions_phase",
            phase="start",
            model=mid,
            parent=parent or None,
            stashed=len(stashed),
            allow_mid_batch=allow_mid_batch,
        )
        set_call_context(phase="decisions-batch", command="run_decisions_batch", model=mid)
        try:
            # rotate_to already takes rotate_exclusive; keep Decisions fn inside another exclusive
            # window so no parallel chat sneaks between rotate-in and classify.
            with rotate_exclusive():
                if not decisions_client.decisions_can_run_without_thrash(allow_if_unloaded=False):
                    try:
                        self.rotate_to(
                            mid,
                            lock_name=lock_name,
                            skip_lock=skip_lock,
                            allow_mid_batch=allow_mid_batch,
                        )
                    except RuntimeError as exc:
                        msg = str(exc)
                        if "Refuse rotate" in msg and not allow_mid_batch:
                            logging.warning(
                                "[decisions-phase] rotate refused (%s) — retry allow_mid_batch=True",
                                msg[:200],
                            )
                            self.rotate_to(
                                mid,
                                lock_name=f"{lock_name}-mid",
                                skip_lock=skip_lock,
                                allow_mid_batch=True,
                            )
                            logging.info("[decisions-phase] decisions mid-batch rotate ok model=%s", mid)
                        else:
                            raise
                with decisions_client.allowing_vram_swap():
                    out = fn()
            log_event("decisions_phase", phase="done", model=mid, ok=True)
            return out
        except Exception as exc:  # noqa: BLE001
            log_event("decisions_phase", phase="error", model=mid, error=str(exc)[:400])
            raise
        finally:
            if parent and not stop_requested():
                try:
                    self.rotate_to(
                        parent,
                        lock_name=f"{lock_name}-return",
                        skip_lock=skip_lock,
                        allow_mid_batch=True,
                    )
                    log_event("decisions_phase", phase="rotated_back", parent_model=parent)
                except Exception as exc:  # noqa: BLE001
                    logging.error("[decisions-phase] rotate back to %s failed: %s", parent, exc)
                    log_event("decisions_phase", phase="rotate_back_failed", error=str(exc)[:400])
            if stashed and parent:
                try:
                    self.restore_model_queue(parent, stashed)
                except Exception as exc:  # noqa: BLE001
                    logging.error("[decisions-phase] restore queue %s failed: %s", parent, exc)

    def drain_model_queue(
        self,
        model: str,
        handler: Callable[[dict[str, Any]], Any],
        *,
        lock_name: str = "model-broker",
        ensure_switch: bool = True,
        skip_lock: bool = False,
        allow_swap: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Drain one model phase. Rotates into model first (drain A → rotate → drain B)."""
        mid = (model or "").strip()
        jobs = list((self._state.get("queues") or {}).get(mid) or [])
        if not jobs:
            return []
        if ensure_switch:
            if allow_swap is False:
                self.switch_active_model(
                    mid,
                    lock_name=lock_name,
                    skip_lock=skip_lock,
                    allow_swap=False,
                )
            else:
                # Default: sanctioned phase rotate (one model, then the next)
                self.rotate_to(mid, lock_name=lock_name, skip_lock=skip_lock)
        results: list[dict[str, Any]] = []
        remaining: list[dict[str, Any]] = []
        deferred = 0
        for i, job in enumerate(jobs):
            if stop_requested():
                deferred = len(jobs) - i
                logging.warning(
                    "[model-broker] stop mid-phase model=%s after %d jobs; drop %d deferred (Raw intact)",
                    mid,
                    i,
                    deferred,
                )
                break
            try:
                out = handler(job)
                results.append(
                    {
                        "id": job.get("id"),
                        "stage": job.get("stage"),
                        "ok": True,
                        "result": out,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logging.exception("[model-broker] job %s failed", job.get("id"))
                remaining.append({**job, "status": "failed", "error": str(exc)})
                results.append(
                    {
                        "id": job.get("id"),
                        "stage": job.get("stage"),
                        "ok": False,
                        "error": str(exc),
                    }
                )
        queues: dict[str, list[dict[str, Any]]] = self._state.setdefault("queues", {})
        # Failed jobs stay for inspection; deferred-on-stop are dropped (Raw still there).
        queues[mid] = remaining
        self._state["active_model"] = mid
        self._save()
        logging.info(
            "[model-broker] phase done model=%s ok=%d fail=%d deferred=%d",
            mid,
            sum(1 for r in results if r.get("ok")),
            sum(1 for r in results if not r.get("ok")),
            deferred,
        )
        return results

    def run_phases(
        self,
        phases: list[tuple[str, Callable[[dict[str, Any]], Any]]],
        *,
        skip_lock: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Explicit rotation: for each (model, handler) drain that model's queue then move on."""
        out: dict[str, list[dict[str, Any]]] = {}
        for model, handler in phases:
            mid = (model or "").strip()
            if not mid:
                continue
            logging.info("[model-broker] === PHASE %s (pending=%d) ===", mid, self.queue_size(mid))
            out[mid] = self.drain_model_queue(mid, handler, skip_lock=skip_lock)
        return out


def heuristic_token_budget(
    *,
    source_count: int = 1,
    total_chars: int = 0,
    code_blocks_count: int = 0,
    code_lines_total: int = 0,
    urls_count: int = 0,
    rag_hits_count: int = 0,
) -> int:
    """Deterministic token budget from yaml token_budget (weights, tiers, options)."""
    return config.calc_token_budget(
        source_count=source_count,
        total_chars=total_chars,
        code_blocks_count=code_blocks_count,
        code_lines_total=code_lines_total,
        urls_count=urls_count,
        rag_hits_count=rag_hits_count,
    )


def clamp_token_budget(value: Any, *, default: int = 16384) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    options = config.token_budget_options()
    if n in options:
        return n
    return min(options, key=lambda b: abs(b - n))


def decide_token_budget_with_inkling(
    metrics: dict[str, Any],
    *,
    model: str = "",
    broker: ModelBroker | None = None,
) -> dict[str, Any]:
    """Select max_tokens from yaml token_budget options without burning LLM wall time by default."""
    emodel = (model or config.agent_model()).strip()
    fallback = heuristic_token_budget(
        source_count=int(metrics.get("source_count") or 1),
        total_chars=int(metrics.get("total_chars") or 0),
        code_blocks_count=int(metrics.get("code_blocks_count") or 0),
        code_lines_total=int(metrics.get("code_lines_total") or 0),
        urls_count=int(metrics.get("urls_count") or 0),
        rag_hits_count=int(metrics.get("rag_hits_count") or 0),
    )
    use_llm = config.env("SECOND_BRAIN_LLM_TOKEN_BUDGET", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not use_llm:
        return {
            "recommended_max_tokens": fallback,
            "reason": "heuristic_unmuzzled",
            "model": emodel,
            "fallback": fallback,
            "source": "heuristic",
        }
    system = (
        f"Ты исполнительный агент `{emodel}`. Выбери бюджет генерации `max_tokens` "
        "для одной заметки второго мозга.\n"
        f"Допустимые значения ТОЛЬКО: {list(config.token_budget_options())}.\n"
        "Правила:\n"
        "- 4096: одиночная короткая заметка без крупного кода\n"
        "- 6144: 1-2 чата или 1-2 блока кода\n"
        "- 8192: 2-4 чата или насыщенный разбор\n"
        "- 12288: 4-6 чатов с кодом/таблицами\n"
        "- 16384: 6+ чатов или длинные листинги\n"
        'Верни ТОЛЬКО JSON: {"recommended_max_tokens": 8192, "reason": "..."}\n'
    )
    user = f"METRICS:\n{json.dumps(metrics, ensure_ascii=False, indent=2)}"

    def _call() -> dict[str, Any]:
        llm = make_chat_openai(
            emodel,
            thinking=False,
            temperature=0,
            max_tokens=180,
            timeout=90,
            max_retries=1,
        )
        resp = llm.invoke([HumanMessage(content=f"{system}\n\n{user}")])
        text = extract_message_text(
            resp, model=emodel, phase="token-budget", command="curate-raw"
        ).strip()
        cleaned = text
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            m = None
            import re

            m = re.search(r"\{[\s\S]*\}", cleaned)
            data = json.loads(m.group(0)) if m else {}
        budget = clamp_token_budget(data.get("recommended_max_tokens"), default=fallback)
        return {
            "recommended_max_tokens": budget,
            "reason": str(data.get("reason") or "inkling").strip() or "inkling",
            "model": emodel,
            "fallback": fallback,
            "source": "inkling",
        }

    try:
        if broker is not None:
            return broker.run_on_model(emodel, _call, ensure_switch=False)
        return _call()
    except Exception as exc:  # noqa: BLE001
        logging.warning("[model-broker] inkling token budget fallback: %s", exc)
        return {
            "recommended_max_tokens": fallback,
            "reason": f"heuristic_fallback:{exc}",
            "model": emodel,
            "fallback": fallback,
            "source": "heuristic",
        }


DELEGATE_INKLING_TOOLS = frozenset(
    {
        "sequentialthinking",
        "web_search",
        "fetch_url",
        "scrape_site",
        "calendar_now",
        "python_calc",
        "todowrite",
        "todoread",
    }
)

INKLING_VAULT_RESEARCH_TOOLS = frozenset(
    {
        "sequentialthinking",
        "wiki_toc",
        "vault_links",
        "vault_rag",
        "vault_grep",
        "obsidian_search",
        "obsidian_list",
        "obsidian_get",
        "todowrite",
        "todoread",
    }
)

VAULT_HANDS_INKLING_TOOLS = frozenset(
    {
        "sequentialthinking",
        "wiki_toc",
        "vault_links",
        "vault_rag",
        "vault_grep",
        "obsidian_get",
        "obsidian_search",
        "obsidian_list",
        "obsidian_put",
        "obsidian_patch",
        "obsidian_append",
        "vault_delete_safe",
        "load_skill",
        "list_skills",
        "calendar_now",
        "python_calc",
        "todowrite",
        "todoread",
    }
)


def _resolve_single_target_note(target_note: str) -> tuple[str, str | None]:
    """Return (resolved_path, error). Refuse when 2+ .md paths are listed."""
    raw = (target_note or "").strip()
    if not raw:
        return "", None
    comma_chunks = [c.strip().strip("'\"") for c in re.split(r"[,;]+", raw) if c.strip()]
    md_comma = [c for c in comma_chunks if c.endswith(".md")]
    if len(md_comma) >= 2:
        return (
            "",
            "TOOL_ERROR SingleNoteScopeError: delegate_to_inkling accepts only 1 "
            f"target_note per call; got {md_comma[:5]}",
        )
    ws_mds = [t.strip("'\"") for t in re.split(r"\s+", raw) if t.strip().endswith(".md")]
    if len(ws_mds) >= 2:
        return (
            "",
            "TOOL_ERROR SingleNoteScopeError: delegate_to_inkling accepts only 1 "
            f"target_note per call; got {ws_mds[:5]}",
        )
    if len(md_comma) == 1:
        return md_comma[0].replace("\\", "/").lstrip("/"), None
    return raw.replace("\\", "/").lstrip("/"), None


def format_subagent_task_envelope(
    task: str,
    *,
    mode: str,
    target_note: str = "",
    questions: str = "",
    scope_families: str = "",
    parent_model: str = "",
    inkling_model: str = "",
) -> str:
    """Cursor/OpenCode-style subagent brief: one target note, think then parallel tools."""
    mode_s = (mode or "web").strip().lower()
    mode_label = "vault deep search" if mode_s == "vault" else "open-web deep research"
    resolved = (target_note or "").strip() or "(unspecified — keep research scoped to the parent note)"
    families = (scope_families or "").strip() or "all relevant vault families"
    q = (questions or "").strip()
    lines = [
        "<cursor_subagent_task>",
        f"SUBAGENT_ROLE: {mode_label} ({inkling_model or config.agent_model()})",
        f"DELEGATED_BY: {parent_model or config.decision_model()}",
        f"SINGLE_TARGET_NOTE: {resolved}",
        f"SCOPE_FAMILIES: {families}",
        "STRICT_SINGLE_NOTE_RULE:",
        f"- This task is scoped to EXACTLY ONE target note (`{resolved}`).",
        "- Do NOT research, combine, or propose edits for a second note.",
        "- You are READ-ONLY with respect to vault notes: never call obsidian_put, "
        "obsidian_patch, or obsidian_append.",
        "- Workflow (OpenCode style): Think first (<think> / sequentialthinking) -> "
        "run independent search/fetch tools in parallel -> verify primary sources -> "
        "emit the structured dossier.",
        "<worker_contract>",
        "- Verify every claim with tools (`wiki_toc`, `vault_links`, `obsidian_get`, "
        "`vault_rag`, or web fetch) before stating it; never guess vault paths or frontmatter.",
        "- Surface root-cause blockers (`missing_source`, `ambiguous_entity`, `contradiction`) "
        "instead of papering over gaps.",
        "- Keep tool calls bounded and parallel; end with a dense evidence summary citing "
        "exact vault paths, `source_notes`, and dates.",
        "- If a fact cannot be verified in budget, one line under `## COULD_NOT_VERIFY` and stop.",
        "</worker_contract>",
    ]
    if q:
        lines.append(f"QUESTIONS:\n{q}")
    lines.append("</cursor_subagent_task>")
    body = (task or "").strip()
    return "\n".join(lines) + ("\n\n" + body if body else "")


def run_inkling_delegate(
    broker: ModelBroker,
    task: str,
    *,
    return_model: str = "",
    inkling_model: str = "",
    max_steps: int = 32,
    max_answer_chars: int = 24000,
    max_tokens: int = 12288,
    allow_mid_batch_delegate: bool = True,
    mode: str = "web",
    target_note: str = "",
    questions: str = "",
    scope_families: str = "",
    skip_rotate: bool = False,
) -> str:
    """Rotate to inkling, run a DeepSearch tool loop, rotate back, return dossier.

    mode: "web" (open-web dossier) or "vault" (wikilink/excerpt dossier for qwen).
    allow_mid_batch_delegate: skip queue-clear refusal so qwen can hand off mid
    synthesize-note batch (pending jobs stay queued).
    """
    from .harness import run_agent_loop
    from .skills import SUBAGENT_PRELOAD_DEFAULT, with_skills

    parent = (return_model or config.decision_model()).strip()
    inkling = (inkling_model or config.agent_model()).strip()
    task_s = (task or "").strip()
    if not task_s:
        return "TOOL_ERROR ValueError: task required"
    resolved_target, target_err = _resolve_single_target_note(target_note)
    if target_err:
        return target_err
    mode_s = (mode or "web").strip().lower()
    if mode_s not in {"web", "vault"}:
        mode_s = "web"
    if mode_s == "vault":
        include_tools = set(INKLING_VAULT_RESEARCH_TOOLS)
        prompt_name = "inkling_vault_deep_search.md"
        agent_name = "delegate-inkling-vault"
        command = "vault_deep_search"
        step_cap = max(1, min(int(max_steps), 16))
    else:
        include_tools = set(DELEGATE_INKLING_TOOLS)
        prompt_name = "inkling_deep_search.md"
        agent_name = "delegate-inkling"
        command = "delegate_to_inkling"
        step_cap = max(1, min(int(max_steps), 40))
    subagent_system = with_skills(
        config.load_prompt(prompt_name),
        SUBAGENT_PRELOAD_DEFAULT,
        max_chars=6000,
    )
    enveloped = format_subagent_task_envelope(
        task_s,
        mode=mode_s,
        target_note=resolved_target,
        questions=questions,
        scope_families=scope_families,
        parent_model=parent,
        inkling_model=inkling,
    )
    log_event(
        "delegate_inkling",
        phase="start",
        parent_model=parent,
        inkling_model=inkling,
        task=task_s[:400],
        target_note=resolved_target[:200],
        allow_mid_batch=allow_mid_batch_delegate,
        mode=mode_s,
    )
    rotate_out: dict[str, Any] = {}
    rotate_back: dict[str, Any] = {}
    from .chat_slots import chat_slot

    prompt_chars = len(subagent_system) + len(enveloped)
    try:
        if not skip_rotate:
            # Parent job already holds wiki-write/curate-raw GPU lock — do not re-acquire.
            rotate_out = broker.rotate_to(
                inkling,
                lock_name="delegate-inkling",
                allow_mid_batch=allow_mid_batch_delegate,
                skip_lock=True,
            )
            log_event(
                "delegate_inkling",
                phase="rotated_to_inkling",
                from_model=str(rotate_out.get("from") or ""),
                to_model=str(rotate_out.get("to") or inkling),
                via=str(rotate_out.get("via") or ""),
                mode=mode_s,
            )
        set_call_context(phase="delegate-inkling", command=command, model=inkling)
        delegate_timeout = config.adaptive_chat_timeout_sec(
            pipeline="wiki_write" if mode_s == "vault" else "curate_write",
            steps=step_cap,
            input_chars=prompt_chars,
        )
        loop_kwargs: dict[str, Any] = {
            "model": inkling,
            "max_steps": step_cap,
            "max_tokens": max_tokens,
            "system_prompt": subagent_system,
            "include_tools": include_tools,
            "agent_name": agent_name,
            "session_id": "",
            "enable_history": False,
            "enable_grounding": False,
            "enable_delegate": False,
            "broker": None,
            "target_note": resolved_target,
            "max_written_notes": 0,
            "thinking": True,
            "max_continuations": 2,
            "timeout": delegate_timeout,
        }
        with chat_slot(input_chars=prompt_chars, max_tokens=max_tokens):
            try:
                result = run_agent_loop(enveloped, **loop_kwargs)
            except TypeError:
                safe = {
                    k: v
                    for k, v in loop_kwargs.items()
                    if k
                    in {
                        "model",
                        "max_steps",
                        "max_tokens",
                        "system_prompt",
                        "include_tools",
                        "agent_name",
                        "session_id",
                        "enable_history",
                        "enable_grounding",
                        "enable_delegate",
                        "broker",
                    }
                }
                result = run_agent_loop(enveloped, **safe)
        answer = str(result.get("answer") or "").strip()
        answer = answer[: max(500, int(max_answer_chars))]
        trace = result.get("trace") or []
        tools_used = [t.get("tool") for t in trace if isinstance(t, dict) and t.get("tool")]
        loop_ok = bool(result.get("ok"))
        # Empty final answer = failed research even if the loop "ok" or tools ran.
        # (Previously a header-only payload ~36 chars was logged as inkling research ok.)
        min_answer = 80
        research_ok = loop_ok and len(answer) >= min_answer
        summary = {
            "ok": research_ok,
            "loop_ok": loop_ok,
            "steps": result.get("steps"),
            "tools": tools_used,
            "error": result.get("error"),
            "answer_chars": len(answer),
        }
        if not research_ok:
            err = summary.get("error") or (
                f"empty_or_short_answer chars={len(answer)} tools={tools_used}"
            )
            log_event(
                "delegate_inkling",
                phase="done",
                ok=False,
                steps=summary["steps"],
                answer_chars=len(answer),
                tools=tools_used,
                error=str(err)[:400],
            )
            return (
                f"TOOL_ERROR {command}: weak_research "
                f"loop_ok={loop_ok} answer_chars={len(answer)} tools={tools_used} "
                f"error={err}"
            )[:1200]
        payload = (
            f"inkling_ok=True mode={mode_s} steps={summary['steps']} tools={tools_used}\n"
            f"{answer}"
        )
        log_event(
            "delegate_inkling",
            phase="done",
            ok=True,
            steps=summary["steps"],
            answer_chars=len(answer),
            tools=tools_used,
            mode=mode_s,
        )
        return payload[: max(500, int(max_answer_chars)) + 400]
    except Exception as exc:  # noqa: BLE001
        log_event("delegate_inkling", phase="error", error=str(exc)[:500], mode=mode_s)
        return f"TOOL_ERROR {command}: {type(exc).__name__}: {exc}"
    finally:
        if not skip_rotate:
            try:
                rotate_back = broker.rotate_to(
                    parent,
                    lock_name="delegate-inkling-return",
                    allow_mid_batch=allow_mid_batch_delegate,
                    skip_lock=True,
                )
                log_event(
                    "delegate_inkling",
                    phase="rotated_back",
                    parent_model=parent,
                    via=str(rotate_back.get("via") or ""),
                    mode=mode_s,
                )
                set_call_context(phase="delegate-return", command=command, model=parent)
            except Exception as exc:  # noqa: BLE001
                logging.error("[delegate] rotate back to %s failed: %s", parent, exc)
                log_event("delegate_inkling", phase="rotate_back_failed", error=str(exc)[:500])

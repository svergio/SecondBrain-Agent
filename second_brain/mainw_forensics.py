"""Crash forensics for MainW GPU kills.

Writes BEFORE each outbound LLM/swap call (fsync), so after host death the last
`mainw-inflight.json` names the suspect request — not context size guesswork.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_lock = threading.Lock()
_dir: Path | None = None
_run_id: str = ""
_enabled: bool = True

_phase: ContextVar[str] = ContextVar("mainw_forensics_phase", default="")
_command: ContextVar[str] = ContextVar("mainw_forensics_command", default="")
_extra: ContextVar[dict[str, Any]] = ContextVar("mainw_forensics_extra", default={})

# req_id -> wall start + snapshot
_inflight_local: dict[str, dict[str, Any]] = {}


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_dir(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "mainw_forensics"


def configure_forensics(vault: Path, *, run_id: str = "") -> Path:
    global _dir, _run_id, _enabled
    raw = os.environ.get("SECOND_BRAIN_MAINW_FORENSICS", "1").strip().lower()
    _enabled = raw not in {"0", "false", "off", "no"}
    path = default_dir(vault)
    path.mkdir(parents=True, exist_ok=True)
    with _lock:
        _dir = path
        if run_id:
            _run_id = run_id
        elif not _run_id:
            _run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if _enabled:
            _recover_stale_inflight(path)
    return path


def set_call_context(*, phase: str = "", command: str = "", **extra: Any) -> None:
    if phase:
        _phase.set(phase)
    if command:
        _command.set(command)
    if extra:
        cur = dict(_extra.get() or {})
        cur.update(extra)
        _extra.set(cur)


def snapshot_call_context() -> dict[str, Any]:
    return {
        "phase": _phase.get() or "",
        "command": _command.get() or "",
        "extra": dict(_extra.get() or {}),
    }


def restore_call_context(snap: dict[str, Any]) -> None:
    _phase.set(str(snap.get("phase") or ""))
    _command.set(str(snap.get("command") or ""))
    _extra.set(dict(snap.get("extra") or {}))


def clear_call_context() -> None:
    _phase.set("")
    _command.set("")
    _extra.set({})


def _paths() -> tuple[Path, Path, Path] | None:
    if not _enabled or _dir is None:
        return None
    return (
        _dir / "mainw-requests.jsonl",
        _dir / "mainw-inflight.json",
        _dir / "mainw-last-suspect.json",
    )


def _fsync_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def _fsync_append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _snapshot_running() -> dict[str, Any]:
    if os.environ.get("SECOND_BRAIN_FORENSICS_SKIP_RUNNING", "").strip() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return {"skipped": True}
    try:
        from .omlx_models import fetch_running_models

        snap = fetch_running_models()
        return {
            "ready": snap.get("ready") or [],
            "loaded": snap.get("loaded") or [],
            "ok": snap.get("ok"),
            "error": snap.get("error"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}


def _recover_stale_inflight(path: Path) -> None:
    inflight = path / "mainw-inflight.json"
    if not inflight.is_file():
        return
    try:
        data = json.loads(inflight.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(data, dict) or data.get("status") != "in_flight":
        return
    suspect = {
        **data,
        "status": "suspect_host_kill",
        "recovered_at": _utc(),
        "note": (
            "Previous process died while this request was in_flight. "
            "Likely last MainW call before GPU/host/ngrok death."
        ),
    }
    try:
        _fsync_write_json(path / "mainw-last-suspect.json", suspect)
        _fsync_append_jsonl(path / "mainw-requests.jsonl", suspect)
        _fsync_write_json(
            path / "mainw-inflight.json",
            {
                "status": "idle",
                "cleared_at": _utc(),
                "recovered_from": data.get("req_id"),
                "note": "stale in_flight archived to mainw-last-suspect.json",
            },
        )
        log.warning(
            "[mainw-forensics] STALE INFLIGHT recovered as suspect req_id=%s model=%s phase=%s chars=%s",
            data.get("req_id"),
            data.get("model"),
            data.get("phase"),
            data.get("prompt_chars"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("[mainw-forensics] recover failed: %s", exc)


def _prompt_stats(prompts: list[str] | None, messages: Any = None) -> dict[str, Any]:
    texts: list[str] = []
    if prompts:
        texts.extend(str(p) for p in prompts)
    elif messages is not None:
        try:
            for m in messages:
                c = getattr(m, "content", m)
                if isinstance(c, str):
                    texts.append(c)
                elif isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            texts.append(str(part.get("text") or ""))
                        else:
                            texts.append(str(part))
                else:
                    texts.append(str(c))
        except Exception:  # noqa: BLE001
            texts.append(str(messages)[:2000])
    joined = "\n".join(texts)
    chars = len(joined)
    return {
        "prompt_chars": chars,
        "prompt_approx_tokens": max(1, chars // 4) if chars else 0,
        "prompt_messages": len(texts),
        "prompt_head": joined[:240].replace("\n", " "),
        "prompt_tail": joined[-240:].replace("\n", " ") if chars > 240 else "",
    }


def begin_request(
    *,
    kind: str,
    model: str = "",
    phase: str = "",
    command: str = "",
    max_tokens: Any = None,
    prompts: list[str] | None = None,
    messages: Any = None,
    extra: dict[str, Any] | None = None,
) -> str | None:
    paths = _paths()
    if paths is None:
        return None
    req_path, inflight_path, _suspect = paths
    req_id = uuid.uuid4().hex[:12]
    stats = _prompt_stats(prompts, messages)
    ctx_extra = _extra.get() or {}
    resolved_max_tokens = (
        max_tokens if max_tokens is not None else ctx_extra.get("max_tokens")
    )
    row: dict[str, Any] = {
        "req_id": req_id,
        "run_id": _run_id,
        "ts_start": _utc(),
        "t0": time.time(),
        "status": "in_flight",
        "kind": kind,
        "model": (model or "").strip() or "unknown",
        "phase": phase or _phase.get() or "",
        "command": command or _command.get() or "",
        "max_tokens": resolved_max_tokens,
        "base_url": (config_api_base_safe()),
        "running_before": _snapshot_running(),
        **stats,
    }
    if extra:
        row["extra"] = extra
    if ctx_extra:
        row["context"] = dict(ctx_extra)
    with _lock:
        _inflight_local[req_id] = {"t0": row["t0"], "model": row["model"]}
        try:
            _fsync_write_json(inflight_path, row)
            _fsync_append_jsonl(req_path, {**row, "event": "begin"})
        except Exception as exc:  # noqa: BLE001
            log.warning("[mainw-forensics] begin write failed: %s", exc)
            return req_id
    log.info(
        "[mainw-forensics] BEGIN req=%s kind=%s model=%s phase=%s chars=%s max_tokens=%s",
        req_id,
        kind,
        row["model"],
        row["phase"],
        row["prompt_chars"],
        resolved_max_tokens,
    )
    return req_id


def end_request(
    req_id: str | None,
    *,
    ok: bool,
    error: str = "",
    usage: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> int | None:
    paths = _paths()
    if paths is None or not req_id:
        return None
    req_path, inflight_path, suspect_path = paths
    t0 = (_inflight_local.get(req_id) or {}).get("t0") or time.time()
    wall_ms = int((time.time() - float(t0)) * 1000)
    row: dict[str, Any] = {
        "req_id": req_id,
        "run_id": _run_id,
        "ts_end": _utc(),
        "event": "end",
        "status": "ok" if ok else "error",
        "ok": ok,
        "wall_ms": wall_ms,
        "error": (error or "")[:800],
        "running_after": _snapshot_running(),
    }
    if usage:
        row["usage"] = usage
    if extra:
        row["extra_end"] = extra
    with _lock:
        _inflight_local.pop(req_id, None)
        try:
            _fsync_append_jsonl(req_path, row)
            # clear inflight only if it still points at this req
            if inflight_path.is_file():
                try:
                    cur = json.loads(inflight_path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    cur = {}
                if cur.get("req_id") == req_id:
                    cleared = {
                        "status": "idle",
                        "cleared_at": _utc(),
                        "last_req_id": req_id,
                        "last_ok": ok,
                    }
                    _fsync_write_json(inflight_path, cleared)
            if not ok and _looks_like_host_kill(error):
                suspect = {
                    **row,
                    "status": "suspect_host_kill",
                    "note": "Request ended with host/ngrok unreachable signature",
                }
                _fsync_write_json(suspect_path, suspect)
        except Exception as exc:  # noqa: BLE001
            log.warning("[mainw-forensics] end write failed: %s", exc)
    log.info(
        "[mainw-forensics] END req=%s ok=%s wall_ms=%s err=%s",
        req_id,
        ok,
        wall_ms,
        (error or "")[:120],
    )
    return wall_ms


def log_event(kind: str, **fields: Any) -> None:
    paths = _paths()
    if paths is None:
        return
    req_path, _, _ = paths
    row = {
        "event": "ops",
        "kind": kind,
        "run_id": _run_id,
        "ts": _utc(),
        **fields,
    }
    try:
        _fsync_append_jsonl(req_path, row)
    except Exception as exc:  # noqa: BLE001
        log.warning("[mainw-forensics] ops write failed: %s", exc)


def config_api_base_safe() -> str:
    try:
        from . import config

        return (config.api_base() or "")[:200]
    except Exception:  # noqa: BLE001
        return ""


def _looks_like_host_kill(error: str) -> bool:
    low = (error or "").lower()
    return any(
        x in low
        for x in (
            "404",
            "500",
            "502",
            "503",
            "connection",
            "unreachable",
            "ngrok",
            "timed out",
            "timeout",
            "reset by peer",
            "eof",
        )
    )


def forensics_active() -> bool:
    return bool(_enabled and _dir is not None)


def forensics_callback() -> Any:
    """LangChain callback: auto-log every ChatOpenAI invoke + usage ledger."""
    from langchain_core.callbacks import BaseCallbackHandler

    class _Handler(BaseCallbackHandler):
        def __init__(self) -> None:
            self._run_to_req: dict[str, str] = {}
            self._run_to_model: dict[str, str] = {}

        def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], **kwargs: Any) -> None:
            inv = kwargs.get("invocation_params") or {}
            model = str(
                inv.get("model")
                or inv.get("model_name")
                or (serialized or {}).get("kwargs", {}).get("model_name")
                or (serialized or {}).get("id", ["?"])[-1]
                or "unknown"
            )
            max_tokens = (
                inv.get("max_tokens")
                or inv.get("max_completion_tokens")
                or (serialized or {}).get("kwargs", {}).get("max_tokens")
                or (_extra.get() or {}).get("max_tokens")
            )
            run_id = str(kwargs.get("run_id") or "")
            req = begin_request(
                kind="chat",
                model=model,
                max_tokens=max_tokens,
                prompts=prompts,
                extra={"lc_run_id": run_id},
            )
            if req and run_id:
                self._run_to_req[run_id] = req
                self._run_to_model[run_id] = model

        def on_llm_end(self, response: Any, **kwargs: Any) -> None:
            run_id = str(kwargs.get("run_id") or "")
            req = self._run_to_req.pop(run_id, None)
            model = self._run_to_model.pop(run_id, "") or "unknown"
            usage = None
            try:
                gens = getattr(response, "generations", None) or []
                if gens and gens[0]:
                    msg = getattr(gens[0][0], "message", None)
                    if msg is not None:
                        from .llm_usage import _extract_usage

                        usage = _extract_usage(msg)
            except Exception:  # noqa: BLE001
                usage = None
            wall = end_request(req, ok=True, usage=usage)
            if usage is not None and req:
                try:
                    from .llm_usage import record_usage_row

                    snap = snapshot_call_context()
                    record_usage_row(
                        model=model,
                        phase=str(snap.get("phase") or ""),
                        command=str(snap.get("command") or ""),
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0),
                        total_tokens=int(usage.get("total_tokens") or 0),
                        wall_ms=wall,
                        extra={"req_id": req, "source": "forensics"},
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("[mainw-forensics] usage ledger failed: %s", exc)

        def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
            run_id = str(kwargs.get("run_id") or "")
            req = self._run_to_req.pop(run_id, None)
            self._run_to_model.pop(run_id, None)
            end_request(req, ok=False, error=str(error))

    return _Handler()


_callback_singleton: Any | None = None


def get_forensics_callbacks() -> list[Any]:
    global _callback_singleton
    if not _enabled:
        return []
    if _callback_singleton is None:
        try:
            _callback_singleton = forensics_callback()
        except Exception as exc:  # noqa: BLE001
            log.warning("[mainw-forensics] callback init failed: %s", exc)
            return []
    return [_callback_singleton]

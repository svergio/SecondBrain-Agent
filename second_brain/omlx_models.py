"""Best-effort oMLX model load/unload helpers (one-GPU / UM)."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

from . import config

# Legacy local oMLX unload list (Mac no longer hosts chat/VLM; MainW llama-swap auto-loads).
DEFAULT_UNLOAD = (
    "Qwen3-ASR-1.7B-8bit",
    "Qwen2-Audio-7B-Instruct-4bit",
    "Kokoro-82M-4bit",
)


def _base_root() -> str:
    # api_base ends with /v1 → strip for /v1/models/{id}/load
    return config.api_base().rstrip("/")


def _auth_headers() -> dict[str, str]:
    key = config.api_key()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _post_on_base(
    base_url: str,
    path: str,
    timeout: float = 30.0,
    *,
    api_key: str = "",
) -> dict[str, Any]:
    base = config.normalize_api_base(base_url or config.api_base())
    if not base:
        return {"ok": False, "error": "empty base_url"}
    url = f"{base.rstrip('/')}{path}"
    key = (api_key or config.api_key() or "").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if "ngrok" in base.lower():
        headers["ngrok-skip-browser-warning"] = "1"
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {"ok": True}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"ok": True, "raw": raw[:200]}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "error": f"HTTP {exc.code}", "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _ngrok_offline_body(body: str) -> bool:
    low = (body or "").lower()
    return "err_ngrok_3200" in low or ("ngrok" in low and "offline" in low) or "ngrok-error-code" in low


def _api_root(base_url: str = "") -> str:
    v1 = config.normalize_api_base(base_url or config.api_base()).rstrip("/")
    if v1.endswith("/v1"):
        return v1[:-3]
    return v1


def _get_on_root(
    path: str,
    *,
    base_url: str = "",
    api_key: str = "",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """GET against llama-swap root (not /v1) — used for /running."""
    root = _api_root(base_url)
    if not root:
        return {"ok": False, "error": "empty base_url"}
    url = f"{root.rstrip('/')}{path}"
    key = (api_key or config.api_key() or "").strip()
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if "ngrok" in url.lower():
        headers["ngrok-skip-browser-warning"] = "1"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if _ngrok_offline_body(raw):
                return {"ok": False, "error": "ngrok_offline", "body": raw[:200]}
            try:
                data = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                return {"ok": False, "error": "non_json", "body": raw[:200]}
            return {"ok": True, "http": int(getattr(resp, "status", resp.getcode())), "data": data}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        if _ngrok_offline_body(body):
            return {"ok": False, "error": "ngrok_offline", "body": body}
        return {"ok": False, "error": f"HTTP {exc.code}", "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def fetch_running_models(*, base_url: str = "", api_key: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """llama-swap GET /running — what is actually in VRAM now (no chat, no load)."""
    out = _get_on_root("/running", base_url=base_url, api_key=api_key, timeout=timeout)
    if not out.get("ok"):
        return {**out, "models": [], "ready": [], "ids": []}
    data = out.get("data")
    models: list[dict[str, Any]] = []
    if isinstance(data, dict):
        # shapes seen: {"running":[{id,state...}]}, {"models":[...]}, or {id: {...}}
        if isinstance(data.get("running"), list):
            models = [m for m in data["running"] if isinstance(m, dict)]
        elif isinstance(data.get("models"), list):
            models = [m for m in data["models"] if isinstance(m, dict)]
        else:
            for k, v in data.items():
                if isinstance(v, dict) and ("state" in v or "status" in v or "model" in v):
                    row = {"id": v.get("id") or v.get("model") or k, **v}
                    models.append(row)
                elif k not in ("ok",) and isinstance(v, str):
                    models.append({"id": k, "state": v})
    elif isinstance(data, list):
        models = [m for m in data if isinstance(m, dict)]

    ids: list[str] = []
    ready: list[str] = []
    for m in models:
        mid = str(m.get("id") or m.get("model") or m.get("name") or "").strip()
        if not mid:
            continue
        ids.append(mid)
        state = str(m.get("state") or m.get("status") or m.get("State") or "").strip().lower()
        if state in ("", "ready", "running", "loaded", "active", "ok"):
            # empty state + present in /running usually means loaded
            ready.append(mid)
    return {
        "ok": True,
        "models": models,
        "ids": ids,
        "ready": ready,
        "raw": data,
    }


def list_available_models(
    *,
    base_url: str = "",
    api_key: str = "",
    timeout: float = 8.0,
    retries: int = 3,
    retry_sleep_sec: float = 0.8,
) -> dict[str, Any]:
    """GET /v1/models — configured ids (does not load weights). Retries ngrok blips."""
    import random
    import time

    v1 = config.normalize_api_base(base_url or config.api_base())
    if not v1:
        return {"ok": False, "error": "empty base_url", "ids": []}
    url = f"{v1.rstrip('/')}/models"
    key = (api_key or config.api_key() or "").strip()
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if "ngrok" in url.lower():
        headers["ngrok-skip-browser-warning"] = "1"
    last_err = "unknown"
    attempts = max(1, min(3, int(retries)))
    for i in range(attempts):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if _ngrok_offline_body(raw):
                    last_err = "ngrok_offline"
                else:
                    data = json.loads(raw) if raw.strip() else {}
                    ids = [str(x.get("id") or "").strip() for x in (data.get("data") or []) if isinstance(x, dict)]
                    ids = [i for i in ids if i]
                    return {"ok": True, "ids": ids, "raw": data, "retries": i}
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
        if i + 1 < attempts:
            base = max(0.2, float(retry_sleep_sec)) * (2**i)
            time.sleep(base + random.uniform(0.0, 0.35))
    return {"ok": False, "error": last_err, "ids": [], "retries": attempts}

def model_is_ready(
    model_id: str,
    *,
    base_url: str = "",
    api_key: str = "",
    retries: int = 3,
    retry_sleep_sec: float = 0.8,
) -> dict[str, Any]:
    """Check VRAM via GET /running with short retries (ngrok blips)."""
    import random
    import time

    mid = (model_id or "").strip()
    last_running: dict[str, Any] = {}
    attempts = max(1, min(3, int(retries)))
    for i in range(attempts):
        running = fetch_running_models(base_url=base_url, api_key=api_key)
        last_running = running
        if running.get("ok"):
            ready_ids = {str(x).strip() for x in (running.get("ready") or [])}
            hit = mid in ready_ids or any(mid == r or mid in r or r in mid for r in ready_ids)
            others = sorted(x for x in ready_ids if x != mid and mid not in x and x not in mid)
            return {
                "ok": True,
                "ready": hit,
                "model": mid,
                "loaded": sorted(ready_ids),
                "others": others,
                "running": running,
                "retries": i,
            }
        if i + 1 < attempts:
            base = max(0.2, float(retry_sleep_sec)) * (2**i)
            time.sleep(base + random.uniform(0.0, 0.35))
    return {"ok": False, "ready": False, "model": mid, "running": last_running, "retries": attempts}


def swap_unload_model(model_id: str, *, base_url: str = "", api_key: str = "", timeout: float = 45.0) -> dict[str, Any]:
    """llama-swap POST /v1/models/{id}/unload (free VRAM before loading executor)."""
    mid = (model_id or "").strip()
    if not mid:
        return {"ok": False, "error": "model_id required"}
    import urllib.parse

    base = base_url or config.api_base()
    quoted = urllib.parse.quote(mid, safe="")
    out = _post_on_base(base, f"/models/{quoted}/unload", timeout=timeout, api_key=api_key)
    if out.get("ok") is False and "404" in str(out.get("error") or ""):
        root = config.normalize_api_base(base).rstrip("/").removesuffix("/v1")
        out = _post_on_base(root, f"/api/models/unload/{quoted}", timeout=timeout, api_key=api_key)
    return out


def swap_load_model(model_id: str, *, base_url: str = "", api_key: str = "", timeout: float = 120.0) -> dict[str, Any]:
    mid = (model_id or "").strip()
    if not mid:
        return {"ok": False, "error": "model_id required"}
    import urllib.parse

    return _post_on_base(
        base_url or config.api_base(),
        f"/models/{urllib.parse.quote(mid, safe='')}/load",
        timeout=timeout,
        api_key=api_key,
    )


def swap_nudge_model(model_id: str, *, base_url: str = "", api_key: str = "", max_tokens: int = 1) -> dict[str, Any]:
    """Exclusive llama-swap: one tiny chat forces executor model into VRAM (drops Inkling)."""
    mid = (model_id or "").strip()
    if not mid:
        return {"ok": False, "error": "model_id required"}
    base = config.normalize_api_base(base_url or config.api_base())
    url = f"{base.rstrip('/')}/chat/completions"
    key = (api_key or config.api_key() or "local").strip()
    body = json.dumps(
        {"model": mid, "messages": [{"role": "user", "content": "."}], "max_tokens": max(1, max_tokens)},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    if "ngrok" in base.lower():
        headers["ngrok-skip-browser-warning"] = "true"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return {"ok": True, "model": mid, "http": resp.status, "body_preview": raw[:120]}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code}", "body": exc.read().decode("utf-8", errors="replace")[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def hybrid_planner_handoff(
    *,
    planner_model: str,
    exec_model: str,
    planner_base: str = "",
) -> dict[str, Any]:
    """After plan: nudge executor on MainW swap only when switching models."""
    if config.env("HYBRID_SKIP_SWAP_HANDOFF", "0").strip().lower() in {"1", "true", "yes"}:
        return {"skipped": True}
    abase = config.api_base()
    key = config.api_key()
    em = (exec_model or "").strip()
    pm = (planner_model or "").strip()
    if em and pm and em == pm:
        return {"ok": True, "same_model": True, "model": em, "planner": pm}
    out: dict[str, Any] = {"nudge": None, "planner": pm}
    if em and (not pm or em != pm):
        nudge = swap_nudge_model(em, base_url=abase, api_key=key, max_tokens=1)
        out["nudge"] = nudge
        logging.info("[hybrid] swap_nudge exec=%s -> %s", em, nudge)
    out["ok"] = True
    return out


def _post(path: str, timeout: float = 30.0) -> dict[str, Any]:
    url = f"{_base_root()}{path}"
    req = urllib.request.Request(url, data=b"{}", headers=_auth_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {"ok": True}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"ok": True, "raw": raw[:200]}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "error": f"HTTP {exc.code}", "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def ensure_bonsai_only(
    *,
    keep: str = "",
    unload: tuple[str, ...] = DEFAULT_UNLOAD,
) -> dict[str, Any]:
    """Unload competing models and load primary text/decision model. Best-effort; never raises."""
    keep = (keep or config.decision_model()).strip()
    result: dict[str, Any] = {"keep": keep, "unloaded": [], "load": None, "errors": []}
    if (
        config.env("SECOND_BRAIN_SKIP_OMLX_LOAD", "").lower() in {"1", "true", "yes"}
        or "ngrok" in config.api_base().lower()
    ):
        result["skipped"] = "llama_swap_auto"
        result["ok"] = True
        logging.info("omlx ensure skipped (llama-swap auto-loads %s on request)", keep)
        return result
    for mid in unload:
        if mid == keep:
            continue
        out = _post(f"/models/{mid}/unload")
        if out.get("ok") is False:
            result["errors"].append({"model": mid, "op": "unload", **out})
            logging.info("omlx unload %s: %s", mid, out.get("error") or out.get("body"))
        else:
            result["unloaded"].append(mid)
    load_out = _post(f"/models/{keep}/load", timeout=120.0)
    result["load"] = load_out
    if load_out.get("ok") is False:
        result["errors"].append({"model": keep, "op": "load", **load_out})
        logging.warning("omlx load %s failed: %s", keep, load_out.get("error") or load_out.get("body"))
    else:
        logging.info("omlx ensure keep=%s unloaded=%s", keep, len(result["unloaded"]))
    result["ok"] = True
    return result

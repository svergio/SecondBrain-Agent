from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent
TOOLS_ROOT = REPO_ROOT / "tools"
DEFAULT_VAULT = Path("/Users/svergio_mel/Desktop/NodeRed/BibLLMsteak/Библиотека")
DEFAULT_ROOTS = [
    Path("/Users/svergio_mel/Desktop/NodeRed"),
    Path("/Users/svergio_mel/Desktop"),
    Path("/Users/svergio_mel/Documents"),
    Path("/Users/svergio_mel/Downloads"),
]
OBSIDIAN_PLUGIN_DATA = DEFAULT_VAULT / ".obsidian/plugins/obsidian-local-rest-api/data.json"
PROMPTS_DIR = PACKAGE_ROOT / "prompts"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


_API_CACHE: dict[str, object] = {"base": "", "source": "", "ts": 0.0}


def normalize_api_base(raw: str) -> str:
    base = raw.replace("host.docker.internal", "127.0.0.1").strip().rstrip("/")
    if not base:
        return ""
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def api_base_primary() -> str:
    return normalize_api_base(env("OMLX_BASE_URL", "http://127.0.0.1:8000/v1"))


def api_base_fallback() -> str:
    return normalize_api_base(env("OMLX_BASE_URL_FALLBACK", ""))


def api_base_probe_ttl_sec() -> int:
    raw = env("OMLX_API_PROBE_TTL_SEC", "300")
    try:
        return max(0, int(raw))
    except ValueError:
        return 300


def invalidate_api_base_cache() -> None:
    _API_CACHE["ts"] = 0.0


def _omlx_request_headers(base: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if "ngrok" in base.lower():
        headers["ngrok-skip-browser-warning"] = "true"
    return headers


def _body_looks_like_ngrok_offline(body: bytes | str) -> bool:
    text = body.decode("utf-8", errors="ignore") if isinstance(body, (bytes, bytearray)) else str(body or "")
    low = text.lower()
    return "err_ngrok_3200" in low or ("ngrok" in low and "offline" in low) or "ngrok-error-code" in low


def probe_api_base(base: str, timeout: float | None = None) -> bool:
    """True if GET {base}/models reaches a real OpenAI-compatible host (not ngrok offline HTML)."""
    norm = normalize_api_base(base)
    if not norm:
        return False
    to = float(timeout if timeout is not None else env("OMLX_API_PROBE_TIMEOUT_SEC", "8") or "8")
    url = f"{norm.rstrip('/')}/models"
    req = urllib.request.Request(url, headers=_omlx_request_headers(norm), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=to) as resp:
            raw = resp.read(4096)
            if _body_looks_like_ngrok_offline(raw):
                return False
            return 200 <= int(getattr(resp, "status", resp.getcode())) < 500
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(4096)
        except Exception:  # noqa: BLE001
            raw = b""
        if _body_looks_like_ngrok_offline(raw):
            return False
        # Auth errors still mean the tunnel/host is reachable.
        return exc.code in (401, 403) or (200 <= exc.code < 500 and exc.code != 404)
    except Exception:  # noqa: BLE001
        return False


def _resolve_api_base_unlocked() -> tuple[str, str]:
    force = env("OMLX_API_BASE_FORCE", "").lower()
    primary = api_base_primary()
    fallback = api_base_fallback()
    if force in ("primary", "fallback"):
        chosen = fallback if force == "fallback" and fallback else primary
        return chosen, f"forced-{force or 'primary'}"
    if probe_api_base(primary):
        return primary, "primary"
    if fallback and probe_api_base(fallback):
        return fallback, "fallback"
    return primary, "primary-unreachable"


def api_base_meta() -> dict[str, str]:
    """Active OpenAI-compatible base URL + how it was chosen."""
    ttl = api_base_probe_ttl_sec()
    now = time.monotonic()
    cached_ts = float(_API_CACHE.get("ts") or 0.0)
    if ttl > 0 and cached_ts and (now - cached_ts) < ttl:
        base = str(_API_CACHE.get("base") or "")
        source = str(_API_CACHE.get("source") or "cached")
        if base:
            return {
                "active": base,
                "source": source,
                "primary": api_base_primary(),
                "fallback": api_base_fallback(),
            }
    base, source = _resolve_api_base_unlocked()
    _API_CACHE["base"] = base
    _API_CACHE["source"] = source
    _API_CACHE["ts"] = now
    return {
        "active": base,
        "source": source,
        "primary": api_base_primary(),
        "fallback": api_base_fallback(),
    }


def api_base() -> str:
    return api_base_meta()["active"]


def api_key() -> str:
    key = env("OMLX_API_KEY")
    if key:
        return key
    for settings in (
        Path.home() / ".omlx" / "settings.json",
        REPO_ROOT / ".omlx-second-brain" / "settings.json",
    ):
        if settings.exists():
            try:
                data = json.loads(settings.read_text(encoding="utf-8"))
                key = (data.get("auth") or {}).get("api_key") or ""
                if key:
                    return key
            except Exception:  # noqa: BLE001
                pass
    return ""


def searx_url() -> str:
    return env("SEARXNG_URL", "http://127.0.0.1:4000").rstrip("/")


def obsidian_api_key() -> str:
    key = env("OBSIDIAN_API_KEY")
    if key:
        return key
    if OBSIDIAN_PLUGIN_DATA.exists():
        try:
            data = json.loads(OBSIDIAN_PLUGIN_DATA.read_text(encoding="utf-8"))
            return str(data.get("apiKey") or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def obsidian_base() -> str:
    protocol = env("OBSIDIAN_PROTOCOL", "https")
    host = env("OBSIDIAN_HOST", "127.0.0.1")
    port = env("OBSIDIAN_PORT", "27124")
    return f"{protocol}://{host}:{port}".rstrip("/")


def default_model() -> str:
    return env(
        "LOCAL_MINI_MODEL",
        env("LOCAL_CURSOR_MODEL", env("OMLX_FAST_MODEL", "qwen4-35b-iq2")),
    )


def decision_model() -> str:
    """200k+ strategic decision maker & curator (qwen4-35b-iq2 / qwen4-iq2)."""
    return env("LOCAL_DECISION_MODEL", env("LOCAL_MINI_MODEL", "qwen4-35b-iq2"))


def text_model() -> str:
    """Long-form vault text (distill, intake, wiki read/write, thought synthesis)."""
    return env("LOCAL_MINI_MODEL", default_model())


def extract_model() -> str:
    return env("LOCAL_EXTRACT_MODEL", text_model())


def agent_model() -> str:
    """Agentic tool-calling & stage executor (inkling-2-mini)."""
    return env("LOCAL_AGENT_MODEL", env("LOCAL_TOOLS_MODEL", "inkling-2-mini"))


def vision_model() -> str:
    """Primary VLM model on MainW swap (qwen25-vl-7b / qwen-vl)."""
    return (
        env("LOCAL_VLM_MODEL")
        or env("OMLX_VISION_MODEL")
        or env("MLX_VISION_MODEL")
        or "qwen25-vl-7b"
    )


def vision_validator_model() -> str:
    """Multimodal validator (qwen4-35b-iq2 or inkling-2-mini, both support image input)."""
    return env("LOCAL_VISION_VALIDATOR_MODEL", decision_model())


_PLANNER_CACHE: dict[str, str] = {}


def planner_model_preferred() -> str:
    """Configured decision/planner id (defaults to qwen4-35b-iq2 for 200k decision making)."""
    raw = env("LOCAL_PLANNER_MODEL", env("HYBRID_PLANNER_MODEL", ""))
    if raw:
        return raw.strip()
    return decision_model().strip()


def planner_api_base() -> str:
    """Optional separate OpenAI API for hybrid planner (Win vLLM / Colibri).

    Default planner and vault text both use ``api_base()`` (MainW llama-swap).
    """
    raw = env("LOCAL_PLANNER_BASE_URL", env("HYBRID_PLANNER_BASE_URL", ""))
    if not raw.strip():
        return ""
    return normalize_api_base(raw)


def planner_api_key() -> str:
    k = env("LOCAL_PLANNER_API_KEY", env("HYBRID_PLANNER_API_KEY", ""))
    return k or api_key()


def _planner_skip_inkling_on_mainw() -> bool:
    """Block inkling on MainW swap when no dedicated planner URL (GGUF inkling2 needs Colibri/vLLM)."""
    if planner_api_base():
        return False
    return env("HYBRID_PLANNER_NO_INKLING", "0").strip().lower() in {"1", "true", "yes"}


def _models_on_base(base: str, *, api_key_override: str = "", timeout: float = 12.0) -> list[str]:
    if not base:
        return []
    url = f"{base.rstrip('/')}/models"
    headers = _omlx_request_headers(base)
    if api_key_override:
        headers["Authorization"] = f"Bearer {api_key_override}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [str(m.get("id") or "") for m in data.get("data", []) if m.get("id")]
    except Exception:  # noqa: BLE001
        return []


def list_swap_model_ids(*, timeout: float = 12.0) -> list[str]:
    return _models_on_base(api_base(), timeout=timeout)


def list_planner_model_ids(*, timeout: float = 12.0) -> list[str]:
    pbase = planner_api_base()
    if pbase:
        return _models_on_base(pbase, api_key_override=planner_api_key(), timeout=timeout)
    return list_swap_model_ids(timeout=timeout)


def _probe_planner_chat(
    model_id: str,
    *,
    base: str = "",
    api_key_override: str = "",
    timeout: float = 25.0,
) -> bool:
    """Minimal completion; False if backend cannot load model."""
    use_base = (base or api_base()).strip()
    url = f"{use_base.rstrip('/')}/chat/completions"
    payload = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "max_tokens": 8,
            "temperature": 0,
        }
    ).encode("utf-8")
    headers = dict(_omlx_request_headers(use_base))
    if api_key_override:
        headers["Authorization"] = f"Bearer {api_key_override}"
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= int(getattr(resp, "status", resp.getcode())) < 300):
                return False
            try:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                msg = (body.get("choices") or [{}])[0].get("message") or {}
                text = " ".join(
                    str(msg.get(k) or "")
                    for k in ("content", "reasoning_content", "reasoning")
                ).upper()
                return "OK" in text or bool(msg.get("content") or msg.get("reasoning_content"))
            except Exception:  # noqa: BLE001
                return True
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").lower()
        if exc.code >= 500 or "inkling" in body or "load model" in body or "architecture" in body:
            return False
        return exc.code < 500
    except Exception:  # noqa: BLE001
        return False


def resolve_planner_model(*, force_refresh: bool = False) -> tuple[str, str, str]:
    """(model_id, source_label, planner_api_base used for chat)."""
    if not force_refresh and _PLANNER_CACHE.get("model"):
        return (
            _PLANNER_CACHE["model"],
            _PLANNER_CACHE.get("source", "cached"),
            _PLANNER_CACHE.get("base", api_base()),
        )

    pbase = planner_api_base()
    chat_base = pbase or api_base()
    pkey = planner_api_key() if pbase else ""

    candidates: list[str] = []
    pref = planner_model_preferred()
    if pref:
        candidates.append(pref)
    if pbase and extract_model() not in candidates:
        candidates.append(extract_model())
    elif not pbase:
        if extract_model() not in candidates:
            candidates.append(extract_model())
        for alias in ("qwen4-35b-iq2", "qwen4-iq2", "inkling-2-mini", "inkling"):
            if alias not in candidates:
                candidates.append(alias)

    if _planner_skip_inkling_on_mainw() and not pbase:
        candidates = [c for c in candidates if "inkling" not in c.lower()]

    available = set(list_planner_model_ids())
    if available:
        ordered = [c for c in candidates if c in available]
        ordered.extend(c for c in candidates if c not in available)
        candidates = ordered

    inkling_pref = bool(
        pref
        and "inkling" in pref.lower()
        and not _planner_skip_inkling_on_mainw()
    )
    if inkling_pref and not pbase:
        ink_id = pref
        if available:
            if pref not in available:
                for c in candidates:
                    if "inkling" in c.lower():
                        ink_id = c
                        break
            if ink_id not in available:
                ink_id = pref
        allow_brilliance = env("HYBRID_ALLOW_BRILLIANCE_PLANNER", "0").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if not allow_brilliance:
            if _probe_planner_chat(ink_id, base=chat_base, api_key_override=pkey):
                _PLANNER_CACHE["model"] = ink_id
                _PLANNER_CACHE["source"] = "inkling_mainw_swap"
                _PLANNER_CACHE["base"] = chat_base
                return ink_id, "inkling_mainw_swap", chat_base
            _PLANNER_CACHE["model"] = ink_id
            _PLANNER_CACHE["source"] = "inkling_mainw_swap_unprobed"
            _PLANNER_CACHE["base"] = chat_base
            return ink_id, "inkling_mainw_swap_unprobed", chat_base

    for mid in candidates:
        if not mid:
            continue
        if _probe_planner_chat(mid, base=chat_base, api_key_override=pkey):
            _PLANNER_CACHE["model"] = mid
            src = "planner_host" if pbase else "mainw_swap"
            if "inkling" in mid.lower():
                src = f"inkling_{src}"
            elif mid != pref:
                src = f"fallback_{src}"
            _PLANNER_CACHE["source"] = src
            _PLANNER_CACHE["base"] = chat_base
            return mid, src, chat_base

    fallback = decision_model()
    _PLANNER_CACHE["model"] = fallback
    _PLANNER_CACHE["source"] = "qwen4_decision_forced"
    _PLANNER_CACHE["base"] = api_base()
    return fallback, "qwen4_decision_forced", api_base()


def invalidate_planner_cache() -> None:
    _PLANNER_CACHE.clear()


def tools_model() -> str:
    return env("LOCAL_TOOLS_MODEL", "inkling-2-mini")


def coder_model() -> str:
    return env("LOCAL_CODER_MODEL", "qwen38-neo-coder-iq2")


def coder_audit_model() -> str:
    return env("LOCAL_CODER_AUDIT_MODEL", decision_model())


def coder_fix_model() -> str:
    return env("LOCAL_CODER_FIX_MODEL", decision_model())


def cursor_model() -> str:
    return env("LOCAL_CURSOR_MODEL", default_model())


# second_brainctl default routing when --model is omitted
TEXT_LLM_COMMANDS = frozenset(
    {
        "chat-distill",
        "curate-raw",
        "wiki-extract",
        "wiki-search",
        "wiki-write",
        "wiki-link",
        "intake",
        "thought-batch",
        "thought-write",
        "thought-prepare",
        "promote",
        "promote-queued",
        "hubs-update",
        "contradict-scan",
        "tg-audio",
        "tg-audio-loop",
    }
)
VISION_LLM_COMMANDS = frozenset({"vlm-ingest"})
AGENT_TOOL_COMMANDS = frozenset({"orchestrate", "orchestrate-hybrid", "evolve", "query"})
CODER_COMMANDS = frozenset()
CODER_AUDIT_COMMANDS = frozenset({"graph-lint", "wiki-audit"})
CODER_FIX_COMMANDS = frozenset({"refactor-apply"})


def model_for_command(command: str, explicit: str = "") -> str:
    if explicit.strip():
        return explicit.strip()
    if command in VISION_LLM_COMMANDS:
        return vision_model()
    if command in CODER_AUDIT_COMMANDS:
        return coder_audit_model()
    if command in CODER_FIX_COMMANDS:
        return coder_fix_model()
    if command in CODER_COMMANDS:
        return coder_model()
    if command in TEXT_LLM_COMMANDS:
        return extract_model()
    if command in AGENT_TOOL_COMMANDS:
        return agent_model()
    return decision_model()


def vault_root() -> Path:
    return Path(env("SECOND_BRAIN_VAULT", str(DEFAULT_VAULT))).expanduser().resolve()


def allowed_roots() -> list[Path]:
    raw = env("LOCAL_MINI_ROOTS")
    if raw:
        return [Path(p).expanduser().resolve() for p in raw.split(":") if p.strip()]
    return [p.resolve() for p in DEFAULT_ROOTS]


def cwd() -> Path:
    return Path(env("LOCAL_MINI_CWD", str(DEFAULT_ROOTS[0]))).resolve()


def load_prompt(name: str, fallback: str = "") -> str:
    path = PROMPTS_DIR / name
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return fallback.strip()

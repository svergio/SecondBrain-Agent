from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent
# Host nest: local-llm-agent/tools/second_brain. Standalone clone: <repo>/second_brain.
REPO_ROOT = (
    PACKAGE_ROOT.parent.parent
    if PACKAGE_ROOT.parent.name == "tools"
    else PACKAGE_ROOT.parent
)
TOOLS_ROOT = REPO_ROOT / "tools"
PROMPTS_DIR = PACKAGE_ROOT / "prompts"
CONFIG_DIR = PACKAGE_ROOT / "config"
LOCALE_DIR = PACKAGE_ROOT / "locale"


def _load_package_dotenv() -> None:
    """Only tools/second_brain/.env — never the host project .env; overrides shell."""
    path = PACKAGE_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ[key] = val


_load_package_dotenv()

# Neutral code fallbacks (ENV -> YAML -> these). BibLLMsteak keeps models in config/second_brain.yaml.
DEFAULT_VAULT = Path.home() / "SecondBrainVault"
DEFAULT_ROOTS = [Path.home()]
DEFAULT_DECISION_MODEL = "decision-model"
DEFAULT_TOOLS_MODEL = "tools-model"
DEFAULT_VISION_MODEL = "vision-model"
DEFAULT_CODER_MODEL = "coder-model"
# Salute GigaAM ASR id (OpenAI-compatible server or local `gigaam` package). See https://github.com/salute-developers/GigaAM
DEFAULT_STT_MODEL = "v4_rnnt"
DEFAULT_EMBEDDINGS_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
# Empty by default: families are discovered from vault dirs + custom-families.json.
# Curate/family-review create organic Russian+tech names (e.g. Работа-DWH, Homelab-и-GPU).
DEFAULT_VAULT_FAMILIES: list[str] = []
DEFAULT_PROTECTED_FOLDERS = ["Важно"]

_COMPUTE_TODO_TOOLS = frozenset(
    {
        "python_calc",
        "todowrite",
        "todoread",
    }
)

_PIPELINE_TOOL_DEFAULTS: dict[str, frozenset[str]] = {
    "curate_decide": frozenset(
        {
            "sequentialthinking",
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_search",
            "obsidian_list",
            "obsidian_get",
            "list_skills",
            "load_skill",
            "calendar_now",
            "todowrite",
            "todoread",
            "memory",
            "session_search",
        }
    ),
    "curate_research": frozenset(
        {
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_search",
            "obsidian_list",
            "obsidian_get",
            "calendar_now",
        }
    ),
    "curate_stage": frozenset(
        {
            "sequentialthinking",
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_search",
            "obsidian_list",
            "list_skills",
            "load_skill",
            "calendar_now",
            "todowrite",
            "todoread",
        }
    ),
    "curate_write": frozenset(
        {
            "sequentialthinking",
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_get",
            "obsidian_search",
            "obsidian_list",
            "list_skills",
            "load_skill",
            "token_budget_calc",
            "calendar_now",
            "vision_peek",
            "transcribe_audio",
            "delegate_to_inkling",
            "vault_deep_search",
            "python_calc",
            "todowrite",
            "todoread",
        }
    ),
    "wiki_extract": frozenset(
        {
            "sequentialthinking",
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_list",
            "obsidian_get",
            "obsidian_search",
            "list_skills",
            "load_skill",
        }
    ),
    "wiki_write": frozenset(
        {
            "sequentialthinking",
            "wiki_toc",
            "vault_links",
            "vault_rag",
            "vault_grep",
            "obsidian_get",
            "obsidian_search",
            "obsidian_list",
            "list_skills",
            "load_skill",
            "token_budget_calc",
            "transcribe_audio",
            "delegate_to_inkling",
            "vault_deep_search",
        }
    ),
    "thought_write": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_get",
            "obsidian_search",
            "obsidian_list",
            "vision_peek",
            "transcribe_audio",
            "list_skills",
            "load_skill",
            "token_budget_calc",
            "calendar_now",
            "delegate_to_inkling",
            "python_calc",
        }
    ),
    "intake": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_get",
            "obsidian_search",
            "obsidian_list",
            "obsidian_put",
            "obsidian_patch",
            "obsidian_append",
            "list_skills",
            "load_skill",
            "delegate_to_inkling",
            "python_calc",
            "todowrite",
            "todoread",
        }
    ),
    "query": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_get",
            "obsidian_search",
            "obsidian_list",
            "web_search",
            "fetch_url",
            "scrape_site",
            "list_skills",
            "load_skill",
            "calendar_now",
        }
        | _COMPUTE_TODO_TOOLS
    ),
    "hybrid_planner": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_status",
            "obsidian_list",
            "obsidian_get",
            "obsidian_search",
            "calendar_now",
            "list_skills",
            "load_skill",
            "todowrite",
            "todoread",
            "plan_write_",
            "plan_update_",
            "plan_read_",
            "python_calc",
            "set_reasoning",
            "memory",
            "session_search",
        }
    ),
    "family_heal": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_search",
            "obsidian_list",
            "obsidian_get",
            "list_skills",
            "load_skill",
        }
    ),
    "family_review": frozenset(
        {
            "sequentialthinking",
            "vault_rag",
            "vault_grep",
            "obsidian_search",
            "obsidian_list",
            "obsidian_get",
            "list_skills",
            "load_skill",
            "calendar_now",
        }
    ),
}

_PIPELINE_STEP_DEFAULTS: dict[str, int] = {
    "curate_decide": 16,
    "curate_research": 4,
    "curate_stage": 32,
    "curate_write": 6,
    "wiki_extract": 8,
    "wiki_write": 4,
    "thought_write": 4,
    "intake": 10,
    "query": 16,
    "hybrid_planner": 24,
    "family_heal": 6,
    "family_review": 8,
}

_PIPELINE_TOKEN_DEFAULTS: dict[str, int] = {
    "curate_decide": 4096,
    "curate_research": 768,
    "curate_stage": 12288,
    "curate_write": 24576,
    "wiki_extract": 4096,
    "wiki_write": 12288,
    "thought_write": 16384,
    "intake": 8192,
    "query": 8192,
    "family_heal": 4096,
    "family_review": 4096,
    "hybrid_planner": 4096,
}

# Slow-prefill research loops: soft fan-out cap per model turn, note-read excerpt size,
# and an absolute summarize trigger (the ratio of a 200k window never fires in practice).
_PIPELINE_INT_DEFAULTS: dict[str, dict[str, int]] = {
    "curate_research": {
        "max_parallel_tools": 4,
        "read_max_chars": 2000,
        "context_summarize_max_input_tokens": 30000,
        "max_candidates_per_shard": 10,
        "parallel_shards": 0,
        "final_max_tokens": 1536,
        "final_timeout_sec": 180,
    },
}

_DEFAULT_PIPELINE_TOOLS = _PIPELINE_TOOL_DEFAULTS
_DEFAULT_PIPELINE_CAPS: dict[str, dict[str, int]] = {
    name: {
        "max_steps": _PIPELINE_STEP_DEFAULTS[name],
        "max_tokens": _PIPELINE_TOKEN_DEFAULTS[name],
    }
    for name in _PIPELINE_STEP_DEFAULTS
}


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_first(*names: str, default: str = "") -> str:
    for name in names:
        if not name:
            continue
        val = env(name)
        if val:
            return val
    return default


_API_CACHE: dict[str, object] = {"base": "", "source": "", "ts": 0.0}
_YAML_CACHE: dict[str, Any] = {"path": "", "data": None, "mtime": None}


def config_path() -> Path:
    """Resolve YAML config path. SECOND_BRAIN_CONFIG overrides search order."""
    override = env("SECOND_BRAIN_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    candidates = [
        Path.cwd() / "config" / "second_brain.yaml",
        PACKAGE_ROOT / "config" / "second_brain.yaml",
        Path.cwd() / "second_brain.yaml",
    ]
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return (PACKAGE_ROOT / "config" / "second_brain.yaml").resolve()


def invalidate_yaml_cache() -> None:
    _YAML_CACHE["path"] = ""
    _YAML_CACHE["data"] = None
    _YAML_CACHE["mtime"] = None


def load_yaml_config(*, force: bool = False) -> dict[str, Any]:
    """Load declarative config. Missing/unreadable file → empty dict (code fallbacks apply)."""
    path = config_path()
    path_s = str(path)
    mtime: float | None = None
    if path.is_file():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
    if (
        not force
        and _YAML_CACHE.get("data") is not None
        and _YAML_CACHE.get("path") == path_s
        and _YAML_CACHE.get("mtime") == mtime
    ):
        data = _YAML_CACHE["data"]
        return data if isinstance(data, dict) else {}
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            import yaml

            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
            elif loaded is not None:
                import logging

                logging.warning("[config] yaml root is not a mapping: %s", path_s)
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.warning("[config] failed to parse yaml %s: %s — using code fallbacks", path_s, exc)
            raw = {}
    _YAML_CACHE["path"] = path_s
    _YAML_CACHE["data"] = raw
    _YAML_CACHE["mtime"] = mtime
    return raw


def yaml_get(*keys: str, default: Any = None) -> Any:
    node: Any = load_yaml_config()
    for key in keys:
        if not isinstance(node, dict):
            return default
        node = node.get(key)
        if node is None:
            return default
    return node


def normalize_api_base(raw: str) -> str:
    base = raw.replace("host.docker.internal", "127.0.0.1").strip().rstrip("/")
    if not base:
        return ""
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def api_base_primary() -> str:
    return normalize_api_base(
        env_first("LLM_BASE_URL", "OMLX_BASE_URL", default="http://127.0.0.1:8000/v1")
    )


def api_base_fallback() -> str:
    return normalize_api_base(
        env_first("LLM_BASE_URL_FALLBACK", "OMLX_BASE_URL_FALLBACK", default="")
    )


def api_base_probe_ttl_sec() -> int:
    raw = env_first(
        "LLM_API_PROBE_TTL_SEC",
        "OMLX_API_PROBE_TTL_SEC",
        default=str(yaml_get("provider", "probe_ttl_sec", default=300)),
    )
    try:
        return max(0, int(raw))
    except ValueError:
        return 300


def invalidate_api_base_cache() -> None:
    _API_CACHE["ts"] = 0.0


def promote_api_base_fallback(*, reason: str = "") -> bool:
    """Pin active base to fallback (ngrok) when it probes OK. Used on ZT blips/timeouts."""
    fb = api_base_fallback()
    if not fb:
        return False
    if not probe_api_base(fb, timeout=12.0):
        return False
    prev = str(_API_CACHE.get("base") or "")
    _API_CACHE["base"] = fb
    _API_CACHE["source"] = f"failover-{reason or 'blip'}"
    _API_CACHE["ts"] = time.monotonic()
    if prev != fb:
        logging.warning(
            "[provider] failover active=%s prev=%s reason=%s",
            fb,
            prev or "(none)",
            reason or "blip",
        )
    return True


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
    default_to = str(yaml_get("provider", "probe_timeout_sec", default=8) or 8)
    to = float(timeout if timeout is not None else env_first(
        "LLM_API_PROBE_TIMEOUT_SEC", "OMLX_API_PROBE_TIMEOUT_SEC", default=default_to
    ) or default_to)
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
        return exc.code in (401, 403) or (200 <= exc.code < 500 and exc.code != 404)
    except Exception:  # noqa: BLE001
        return False


def _resolve_api_base_unlocked() -> tuple[str, str]:
    force = env_first("LLM_API_BASE_FORCE", "OMLX_API_BASE_FORCE", default="").lower()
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
    key = env_first("LLM_API_KEY", "OMLX_API_KEY", default="")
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


def provider_timeout_sec() -> int:
    raw = env("LLM_TIMEOUT_SEC", str(yaml_get("provider", "timeout_sec", default=600) or 600))
    try:
        return max(30, int(raw))
    except ValueError:
        return 600


def swap_manage_vram() -> bool:
    env_raw = env("SECOND_BRAIN_SWAP_MANAGE_VRAM")
    if env_raw:
        return env_raw.lower() in {"1", "true", "yes", "on"}
    val = yaml_get("provider", "swap_manage_vram", default=True)
    return bool(val) if not isinstance(val, str) else val.lower() in {"1", "true", "yes", "on"}


def searx_url() -> str:
    return env("SEARXNG_URL", "http://127.0.0.1:4000").rstrip("/")


def obsidian_plugin_data_path() -> Path:
    return vault_root() / ".obsidian/plugins/obsidian-local-rest-api/data.json"


# Backward-compatible name (resolved at call sites that still import the constant).
OBSIDIAN_PLUGIN_DATA = DEFAULT_VAULT / ".obsidian/plugins/obsidian-local-rest-api/data.json"


def obsidian_api_key() -> str:
    key = env("OBSIDIAN_API_KEY")
    if key:
        return key
    plugin = obsidian_plugin_data_path()
    if plugin.exists():
        try:
            data = json.loads(plugin.read_text(encoding="utf-8"))
            return str(data.get("apiKey") or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def obsidian_base() -> str:
    protocol = env("OBSIDIAN_PROTOCOL", "https")
    host = env("OBSIDIAN_HOST", "127.0.0.1")
    port = env("OBSIDIAN_PORT", "27124")
    return f"{protocol}://{host}:{port}".rstrip("/")


def obsidian_rest_enabled() -> bool:
    raw = env("OBSIDIAN_REST")
    if raw:
        return raw.lower() not in {"0", "false", "off", "no"}
    val = yaml_get("vault", "obsidian", "rest", default=True)
    if isinstance(val, bool):
        return val
    if val is None:
        return True
    return str(val).strip().lower() not in {"0", "false", "off", "no"}


def _yaml_model(role: str, default: str = "") -> str:
    val = yaml_get("models", role, default="")
    if isinstance(val, dict):
        return str(val.get("model") or default).strip()
    return str(val or default).strip()


def default_model() -> str:
    return env_first(
        "LOCAL_MINI_MODEL",
        "LOCAL_CURSOR_MODEL",
        "OMLX_FAST_MODEL",
        default=_yaml_model("decision", DEFAULT_DECISION_MODEL) or DEFAULT_DECISION_MODEL,
    )


def decision_model() -> str:
    """Strategic decision maker & curator (YAML role: models.decision)."""
    return env_first(
        "LOCAL_DECISION_MODEL",
        "LOCAL_MINI_MODEL",
        default=_yaml_model("decision", DEFAULT_DECISION_MODEL) or DEFAULT_DECISION_MODEL,
    )


DEFAULT_DECISIONS_MODEL = "nemotron-decision"
DEFAULT_DECISIONS_ALIASES = (
    "nemotron-decision",
    "nemotron",
    "decisions",
    "decision",
    "openjev-2",
    "openjev",
    "jev",
)


def _yaml_decisions_get(key: str, default: Any = None) -> Any:
    """Classifier config under `decisions:` (legacy key `jev:` still accepted)."""
    val = yaml_get("decisions", key, default=None)
    if val is not None and val != "":
        return val
    return yaml_get("jev", key, default=default)


def decisions_model() -> str:
    """Decisions classifier slot on llama-swap (YAML role: models.decisions)."""
    explicit = env_first(
        "DECISIONS_MODEL",
        "LOCAL_DECISIONS_MODEL",
        "JEV_MODEL",
        "LOCAL_JEV_MODEL",
        default="",
    )
    configured = (
        explicit
        or _yaml_model("decisions", "")
        or _yaml_model("jev", "")
        or DEFAULT_DECISIONS_MODEL
    )
    # Prefer an id that actually exists on the provider when possible.
    try:
        from .omlx_models import list_available_models

        avail = list_available_models()
        ids = [str(x) for x in (avail.get("ids") or [])] if avail.get("ok") else []
        if ids:
            for cand in (configured, *DEFAULT_DECISIONS_ALIASES):
                if cand in ids:
                    return cand
            hits: list[str] = []
            for cand in (configured, *DEFAULT_DECISIONS_ALIASES):
                for a in ids:
                    if cand == a or cand in a or a in cand:
                        hits.append(a)
            if hits:
                # Prefer nemotron* / decisions, then longest id (legacy openjev aliases last).
                hits = sorted(
                    set(hits),
                    key=lambda x: (
                        0 if "nemotron" in x else 1 if "decision" in x else 2,
                        -len(x),
                        x,
                    ),
                )
                return hits[0]
    except Exception:  # noqa: BLE001
        pass
    return configured


def decisions_rerank_enabled() -> bool:
    env_raw = env("DECISIONS_RERANK") or env("JEV_RERANK")
    if env_raw:
        return env_raw.lower() in {"1", "true", "yes", "on"}
    val = _yaml_decisions_get("rerank_enabled", default=True)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def text_model() -> str:
    """Long-form vault text (distill, intake, wiki read/write, thought synthesis)."""
    return env("LOCAL_MINI_MODEL", default_model())


def extract_model() -> str:
    return env("LOCAL_EXTRACT_MODEL", text_model())


def agent_model() -> str:
    """Agentic tool-calling & stage executor (YAML role: models.tools)."""
    return env_first(
        "LOCAL_AGENT_MODEL",
        "LOCAL_TOOLS_MODEL",
        default=_yaml_model("tools", DEFAULT_TOOLS_MODEL) or DEFAULT_TOOLS_MODEL,
    )


def handbook_model() -> str:
    return env_first(
        "LOCAL_HANDBOOK_MODEL",
        default=_yaml_model("handbook", "") or decision_model(),
    )


def maintainer_model() -> str:
    return env_first(
        "LOCAL_MAINTAINER_MODEL",
        default=_yaml_model("maintainer", "") or agent_model(),
    )


def vision_model() -> str:
    """Primary VLM for screenshots / OCR PDF (YAML role: models.vision)."""
    return (
        env("LOCAL_VLM_MODEL")
        or env("OMLX_VISION_MODEL")
        or env("MLX_VISION_MODEL")
        or _yaml_model("vision", DEFAULT_VISION_MODEL)
        or DEFAULT_VISION_MODEL
    )


def stt_model() -> str:
    """Speech-to-text model id (YAML role: models.stt). GigaAM / Whisper / Qwen-ASR via OpenAI API or local gigaam."""
    return (
        env("LOCAL_STT_MODEL")
        or _yaml_model("stt", DEFAULT_STT_MODEL)
        or DEFAULT_STT_MODEL
    )


def audio_backend() -> str:
    """openai (HTTP /audio/transcriptions) | gigaam (local salute-developers/GigaAM) | auto."""
    raw = (
        env("LOCAL_AUDIO_BACKEND")
        or str(yaml_get("audio", "backend", default="auto") or "auto")
    ).strip().lower()
    if raw in {"openai", "http", "api"}:
        return "openai"
    if raw in {"gigaam", "local", "native"}:
        return "gigaam"
    return "auto"


def stt_language() -> str:
    """STT language hint (ENV LOCAL_STT_LANG or YAML audio.language)."""
    raw = env("LOCAL_STT_LANG")
    if raw:
        return raw.strip()
    yaml_lang = yaml_get("audio", "language", default="")
    if isinstance(yaml_lang, str) and yaml_lang.strip():
        return yaml_lang.strip()
    return "Russian"


def stt_prompt() -> str:
    """Optional ASR prompt (ENV LOCAL_STT_PROMPT or YAML audio.prompt). Empty → pipeline default."""
    raw = env("LOCAL_STT_PROMPT")
    if raw:
        return raw.strip()
    yaml_prompt = yaml_get("audio", "prompt", default="")
    if isinstance(yaml_prompt, str):
        return yaml_prompt.strip()
    return ""


def audio_api_base() -> str:
    """OpenAI-compatible base for /audio/transcriptions (ENV → YAML audio.base_url → LLM/VLM base)."""
    raw = (
        env("LOCAL_AUDIO_BASE_URL")
        or env("LOCAL_VLM_BASE_URL")
        or str(yaml_get("audio", "base_url", default="") or "").strip()
        or api_base()
        or "http://127.0.0.1:8000/v1"
    )
    return normalize_api_base(raw) or "http://127.0.0.1:8000/v1"


def audio_api_key() -> str:
    return (
        env("LOCAL_AUDIO_API_KEY")
        or env("LOCAL_VLM_API_KEY")
        or api_key()
        or "local"
    )


def vision_validator_model() -> str:
    """Multimodal validator (defaults to decision model)."""
    return env("LOCAL_VISION_VALIDATOR_MODEL", decision_model())


_PLANNER_CACHE: dict[str, str] = {}


def planner_model_preferred() -> str:
    """Configured decision/planner id."""
    raw = env("LOCAL_PLANNER_MODEL", env("HYBRID_PLANNER_MODEL", ""))
    if raw:
        return raw.strip()
    return decision_model().strip()


def planner_api_base() -> str:
    """Optional separate OpenAI API for hybrid planner."""
    raw = env("LOCAL_PLANNER_BASE_URL", env("HYBRID_PLANNER_BASE_URL", ""))
    if not raw.strip():
        return ""
    return normalize_api_base(raw)


def planner_api_key() -> str:
    k = env("LOCAL_PLANNER_API_KEY", env("HYBRID_PLANNER_API_KEY", ""))
    return k or api_key()


def _planner_skip_tools_on_swap() -> bool:
    """Block tools-model on shared swap when no dedicated planner URL."""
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


def planner_candidates() -> list[str]:
    raw = yaml_get("models", "planner_candidates", default=None)
    out: list[str] = []
    if isinstance(raw, list):
        out = [str(x).strip() for x in raw if str(x).strip()]
    if out:
        return out
    for mid in (decision_model(), agent_model(), extract_model()):
        if mid and mid not in out:
            out.append(mid)
    return out


def heavy_models() -> frozenset[str]:
    raw = yaml_get("models", "heavy", default=None)
    if isinstance(raw, list) and raw:
        return frozenset(str(x).strip() for x in raw if str(x).strip())
    base = {m for m in (decision_model(), agent_model(), vision_model(), decisions_model()) if m and not m.endswith("-model")}
    return frozenset(base)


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
        tools_id = (agent_model() or "").lower()
        if (
            exc.code >= 500
            or (tools_id and tools_id in body)
            or "inkling" in body
            or "load model" in body
            or "architecture" in body
        ):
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
    tools_id = (agent_model() or "").strip().lower()

    candidates: list[str] = []
    pref = planner_model_preferred()
    if pref:
        candidates.append(pref)
    for alias in planner_candidates():
        if alias not in candidates:
            candidates.append(alias)
    if extract_model() not in candidates:
        candidates.append(extract_model())

    if _planner_skip_tools_on_swap() and not pbase:
        candidates = [
            c
            for c in candidates
            if tools_id not in c.lower() and "inkling" not in c.lower()
        ]

    available = set(list_planner_model_ids())
    if available:
        ordered = [c for c in candidates if c in available]
        ordered.extend(c for c in candidates if c not in available)
        candidates = ordered

    tools_pref = bool(
        pref
        and (
            (tools_id and tools_id in pref.lower())
            or "inkling" in pref.lower()
        )
        and not _planner_skip_tools_on_swap()
    )
    if tools_pref and not pbase:
        ink_id = pref
        if available:
            if pref not in available:
                for c in candidates:
                    if (tools_id and tools_id in c.lower()) or "inkling" in c.lower():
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
                _PLANNER_CACHE["source"] = "tools_main_swap"
                _PLANNER_CACHE["base"] = chat_base
                return ink_id, "tools_main_swap", chat_base
            _PLANNER_CACHE["model"] = ink_id
            _PLANNER_CACHE["source"] = "tools_main_swap_unprobed"
            _PLANNER_CACHE["base"] = chat_base
            return ink_id, "tools_main_swap_unprobed", chat_base

    for mid in candidates:
        if not mid:
            continue
        if _probe_planner_chat(mid, base=chat_base, api_key_override=pkey):
            _PLANNER_CACHE["model"] = mid
            src = "planner_host" if pbase else "main_swap"
            if (tools_id and tools_id in mid.lower()) or "inkling" in mid.lower():
                src = f"tools_{src}"
            elif mid != pref:
                src = f"fallback_{src}"
            _PLANNER_CACHE["source"] = src
            _PLANNER_CACHE["base"] = chat_base
            return mid, src, chat_base

    fallback = decision_model()
    _PLANNER_CACHE["model"] = fallback
    _PLANNER_CACHE["source"] = "decision_forced"
    _PLANNER_CACHE["base"] = api_base()
    return fallback, "decision_forced", api_base()


def invalidate_planner_cache() -> None:
    _PLANNER_CACHE.clear()


def tools_model() -> str:
    return env("LOCAL_TOOLS_MODEL", _yaml_model("tools", DEFAULT_TOOLS_MODEL) or DEFAULT_TOOLS_MODEL)


def coder_model() -> str:
    return env("LOCAL_CODER_MODEL", _yaml_model("coder", DEFAULT_CODER_MODEL) or DEFAULT_CODER_MODEL)


def coder_audit_model() -> str:
    return env("LOCAL_CODER_AUDIT_MODEL", decision_model())


def coder_fix_model() -> str:
    return env("LOCAL_CODER_FIX_MODEL", decision_model())


def cursor_model() -> str:
    return env("LOCAL_CURSOR_MODEL", default_model())


def embeddings_backend() -> str:
    env_b = env("VAULT_RAG_EMBED_BACKEND")
    if env_b:
        return env_b.strip().lower()
    raw = yaml_get("models", "embeddings", "backend", default="st")
    return str(raw or "st").strip().lower()


def embeddings_model() -> str:
    env_m = env("VAULT_RAG_EMBED_MODEL")
    if env_m:
        return env_m
    raw = yaml_get("models", "embeddings", "model", default=DEFAULT_EMBEDDINGS_MODEL)
    return str(raw or DEFAULT_EMBEDDINGS_MODEL).strip()


def harness_flag(name: str, *, env_names: tuple[str, ...] = (), default: bool = True) -> bool:
    for ename in env_names:
        raw = env(ename)
        if raw:
            return raw.lower() not in {"0", "false", "off", "no"}
    val = yaml_get("harness", name, default=None)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() not in {"0", "false", "off", "no"}


def headroom_enabled_default() -> bool:
    return harness_flag("headroom_enabled", env_names=("SECOND_BRAIN_HEADROOM",), default=True)


def headroom_mode_default() -> str:
    raw = env("SECOND_BRAIN_HEADROOM_MODE")
    if raw:
        mode = raw.lower()
        return mode if mode in {"agent", "chat"} else "agent"
    mode = str(yaml_get("harness", "headroom_mode", default="agent") or "agent").lower()
    return mode if mode in {"agent", "chat"} else "agent"


def headroom_model_limit_default() -> int:
    raw = env("SECOND_BRAIN_HEADROOM_MODEL_LIMIT")
    if not raw:
        raw = str(yaml_get("harness", "headroom_model_limit", default=68266) or 68266)
    try:
        return max(8_000, int(raw))
    except ValueError:
        return 68_266


def context_summarize_enabled_default() -> bool:
    return harness_flag(
        "context_summarize_enabled",
        env_names=("SECOND_BRAIN_CONTEXT_SUMMARIZE",),
        default=True,
    )


def context_summarize_ratio_default() -> float:
    raw = env("SECOND_BRAIN_CONTEXT_SUMMARIZE_RATIO")
    if not raw:
        raw = str(yaml_get("harness", "context_summarize_ratio", default=0.80) or 0.80)
    try:
        return min(0.98, max(0.50, float(raw)))
    except ValueError:
        return 0.80


def context_summarize_target_tokens() -> int:
    raw = env("SECOND_BRAIN_CONTEXT_SUMMARIZE_TARGET")
    if not raw:
        raw = str(yaml_get("harness", "context_summarize_target_tokens", default=20000) or 20000)
    try:
        return max(4_000, int(raw))
    except ValueError:
        return 20_000


def context_summarize_trigger_tokens(limit: int) -> int:
    """Prompt-token level that triggers summarization: ratio of limit, capped by a practical working window.

    The nominal limit (200k) is far above what a shared llama slot prefills quickly, so an absolute cap keeps
    long tool loops from paying minutes of prefill per step.
    """
    by_ratio = int(limit * context_summarize_ratio_default())
    raw = env("SECOND_BRAIN_CONTEXT_SUMMARIZE_MAX_INPUT")
    if not raw:
        raw = str(yaml_get("harness", "context_summarize_max_input_tokens", default=0) or 0)
    try:
        cap = int(raw)
    except ValueError:
        cap = 0
    return min(by_ratio, cap) if cap > 0 else by_ratio


def context_summarize_protect_default() -> int:
    raw = env("SECOND_BRAIN_CONTEXT_SUMMARIZE_PROTECT")
    if not raw:
        raw = str(yaml_get("harness", "context_summarize_protect_recent", default=6) or 6)
    try:
        return max(2, int(raw))
    except ValueError:
        return 6


_TOKEN_OPTIONS_DEFAULT = (4096, 6144, 8192, 12288, 16384, 24576, 32768, 49152, 65536)
_TOKEN_WEIGHTS_DEFAULT = {
    "per_source": 1500,
    "chars_divisor": 30,
    "per_code_block": 500,
    "per_code_line": 10,
    "per_url": 50,
    "per_rag_hit": 100,
}
_TOKEN_TIERS_DEFAULT = (
    {"tokens": 16384},
    {"tokens": 24576, "min_score": 8000, "min_sources": 2, "min_code_blocks": 2},
    {"tokens": 32768, "min_score": 16000, "min_sources": 4, "min_code_lines": 120},
    {"tokens": 49152, "min_score": 32000},
    {"tokens": 65536, "min_score": 64000},
)


_TIER_KEYS = ("tokens", "min_score", "min_sources", "min_code_blocks", "min_code_lines")


def _token_budget_section() -> dict[str, Any]:
    raw = yaml_get("token_budget", default={})
    return raw if isinstance(raw, dict) else {}


def token_budget_options() -> tuple[int, ...]:
    raw = _token_budget_section().get("options")
    vals: list[int] = []
    if isinstance(raw, list):
        for item in raw:
            try:
                vals.append(max(256, int(item)))
            except (TypeError, ValueError):
                continue
    return tuple(sorted(set(vals))) if vals else _TOKEN_OPTIONS_DEFAULT


def token_budget_max_output() -> int:
    raw = env("SECOND_BRAIN_MAX_OUTPUT_TOKENS") or _token_budget_section().get("max_output_cap")
    try:
        return max(1024, int(raw))
    except (TypeError, ValueError):
        return max(token_budget_options())


def token_budget_weights() -> dict[str, int]:
    out = dict(_TOKEN_WEIGHTS_DEFAULT)
    raw = _token_budget_section().get("weights")
    if isinstance(raw, dict):
        for key in out:
            try:
                out[key] = max(1, int(raw[key])) if key in raw else out[key]
            except (TypeError, ValueError):
                continue
    return out


def token_budget_tiers() -> tuple[dict[str, int], ...]:
    raw = _token_budget_section().get("tiers")
    tiers: list[dict[str, int]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                tier = {k: int(v) for k, v in item.items() if k in _TIER_KEYS}
            except (TypeError, ValueError):
                continue
            if tier.get("tokens"):
                tiers.append(tier)
    return tuple(sorted(tiers, key=lambda t: t["tokens"])) if tiers else _TOKEN_TIERS_DEFAULT


def snap_token_budget(value: int) -> int:
    options = token_budget_options()
    capped = min(int(value), token_budget_max_output())
    fits = [o for o in options if o <= capped]
    return fits[-1] if fits else options[0]


def calc_token_budget(
    *,
    source_count: int = 1,
    total_chars: int = 0,
    code_blocks_count: int = 0,
    code_lines_total: int = 0,
    urls_count: int = 0,
    rag_hits_count: int = 0,
    floor: int = 0,
) -> int:
    w = token_budget_weights()
    n = max(1, int(source_count))
    score = n * w["per_source"] + max(0, int(total_chars)) // w["chars_divisor"]
    score += max(0, int(code_blocks_count)) * w["per_code_block"]
    score += max(0, int(code_lines_total)) * w["per_code_line"]
    score += max(0, int(urls_count)) * w["per_url"] + max(0, int(rag_hits_count)) * w["per_rag_hit"]
    facts = {
        "min_score": score,
        "min_sources": n,
        "min_code_blocks": max(0, int(code_blocks_count)),
        "min_code_lines": max(0, int(code_lines_total)),
    }
    tokens = 0
    for tier in token_budget_tiers():
        conds = [k for k in facts if k in tier]
        # A tier matches when any of its thresholds is met; a tier with none is the baseline.
        if not conds or any(facts[k] >= tier[k] for k in conds):
            tokens = tier["tokens"]
    return snap_token_budget(max(tokens, int(floor)))


def context_summarize_max_tokens_default() -> int:
    raw = env("SECOND_BRAIN_CONTEXT_SUMMARIZE_MAX_TOKENS")
    if not raw:
        raw = str(yaml_get("harness", "context_summarize_max_tokens", default=900) or 900)
    try:
        return max(256, min(4096, int(raw)))
    except ValueError:
        return 900


def history_enabled_default() -> bool:
    return harness_flag("history_enabled", env_names=("SECOND_BRAIN_AGENT_HISTORY",), default=True)


def allow_delegate_default() -> bool:
    return harness_flag(
        "allow_delegate",
        env_names=("SECOND_BRAIN_CURATE_ALLOW_DELEGATE",),
        default=True,
    )


def pipeline_section(name: str) -> dict[str, Any]:
    raw = yaml_get("pipelines", name, default=None)
    return raw if isinstance(raw, dict) else {}


def pipeline_tools(name: str, default: frozenset[str] | None = None) -> frozenset[str]:
    sec = pipeline_section(name)
    tools = sec.get("tools")
    if isinstance(tools, list) and tools:
        return frozenset(str(t).strip() for t in tools if str(t).strip())
    if default is not None:
        return frozenset(default)
    return frozenset(_PIPELINE_TOOL_DEFAULTS.get(name, frozenset()))


def chat_slots() -> int:
    """Concurrent same-model chat generations (llama-server -np). Env overrides yaml."""
    env_raw = (env("SECOND_BRAIN_CHAT_SLOTS", "") or "").strip()
    if env_raw:
        try:
            return max(1, min(8, int(env_raw)))
        except ValueError:
            pass
    raw = yaml_get("pipelines", "chat_slots", default=None)
    if raw is None:
        raw = yaml_get("chat_slots", default=3)
    try:
        return max(1, min(8, int(raw if raw is not None else 3)))
    except (TypeError, ValueError):
        return 3


def chat_slot_max_chars() -> int:
    env_raw = (env("SECOND_BRAIN_CHAT_SLOT_MAX_CHARS", "") or "").strip()
    if env_raw:
        try:
            return max(0, int(env_raw))
        except ValueError:
            pass
    raw = yaml_get("pipelines", "chat_slot_max_chars", default=80_000)
    try:
        return max(0, int(raw if raw is not None else 80_000))
    except (TypeError, ValueError):
        return 80_000


def chat_slot_kv_tokens() -> int:
    env_raw = (env("SECOND_BRAIN_CHAT_SLOT_KV_TOKENS", "") or "").strip()
    if env_raw:
        try:
            val = int(env_raw)
            if val > 0:
                return val
        except ValueError:
            pass
    raw = yaml_get("pipelines", "chat_slot_kv_tokens", default=0)
    try:
        val = int(raw or 0)
    except (TypeError, ValueError):
        val = 0
    if val > 0:
        return val
    return int(headroom_model_limit_default() * 0.85)


def pipeline_max_steps(name: str, default: int | None = None) -> int:
    sec = pipeline_section(name)
    raw = sec.get("max_steps")
    fallback = _PIPELINE_STEP_DEFAULTS.get(name, 8) if default is None else default
    try:
        return max(1, int(raw if raw is not None else fallback))
    except (TypeError, ValueError):
        return max(1, int(fallback))


def pipeline_int(name: str, key: str, default: int = 0) -> int:
    sec = pipeline_section(name)
    raw = sec.get(key)
    fallback = _PIPELINE_INT_DEFAULTS.get(name, {}).get(key, default)
    try:
        return max(0, int(raw if raw is not None else fallback))
    except (TypeError, ValueError):
        return max(0, int(fallback))


def pipeline_max_tokens(name: str, default: int | None = None) -> int:
    sec = pipeline_section(name)
    raw = sec.get("max_tokens")
    fallback = _PIPELINE_TOKEN_DEFAULTS.get(name, 1200) if default is None else default
    try:
        return max(64, int(raw if raw is not None else fallback))
    except (TypeError, ValueError):
        return max(64, int(fallback))


def pipeline_timeout_sec(name: str, default: int | None = None) -> float:
    """Per-pipeline chat timeout in seconds.

    yaml ``timeout_sec: 0`` = no practical client kill (24h cap; OpenAI SDK
    still needs a finite timeout). Omitting the key falls back to provider.timeout_sec.
    """
    sec = pipeline_section(name)
    if "timeout_sec" not in sec:
        if default is not None:
            try:
                d = float(default)
            except (TypeError, ValueError):
                return float(provider_timeout_sec())
            return 86400.0 if d <= 0 else max(30.0, d)
        return float(provider_timeout_sec())
    raw = sec.get("timeout_sec")
    if raw is None:
        return float(provider_timeout_sec())
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(provider_timeout_sec())
    if val <= 0:
        return 86400.0
    return max(30.0, val)


def adaptive_chat_timeout_sec(
    *,
    pipeline: str = "",
    steps: int = 1,
    input_chars: int = 0,
    env_override: str = "",
) -> float:
    """Gentler chat timeout for slow MoE / multi-step loops.

    Prefer pipeline ``timeout_sec: 0`` (24h). Otherwise grow with steps/input and
    never sit below provider timeout. Env override (e.g. HYBRID_PLANNER_TIMEOUT_SEC)
    wins when set and > 0; 0 means uncapped (24h).
    """
    if env_override.strip():
        try:
            ov = float(env_override.strip())
        except ValueError:
            ov = -1.0
        if ov == 0:
            return 86400.0
        if ov > 0:
            return max(30.0, ov)
    base = pipeline_timeout_sec(pipeline) if pipeline else float(provider_timeout_sec())
    if base >= 86400.0:
        return base
    step_n = max(1, int(steps or 1))
    # Slow local MoE: ~2–3 min think + tools per step; cap growth so one call is not infinite.
    step_budget = float(step_n * 180)
    size_budget = float(max(120, min(7200, (max(0, int(input_chars)) // 40))))
    return min(max(base, step_budget, size_budget), max(base, 7200.0))


def slot_watchdog_sec() -> int:
    raw = env("SECOND_BRAIN_SLOT_WATCHDOG_SEC") or str(yaml_get("harness", "slot_watchdog_stuck_sec", default=600) or 0)
    try:
        return max(0, int(raw))
    except ValueError:
        return 600


def sized_call_timeout_sec(*, input_chars: int, max_tokens: int, ceiling: float = 0) -> float:
    # Measured MainW Qwen IQ2 prefill ~30–37 tok/s; decode budget stays ~25 tok/s.
    # Slot watchdog unloads frozen progress tuples only — do not cap client timeout at stuck_sec+60,
    # or honest long prefills (e.g. ~26k prompt tok ≈ 12–14 min) die while still progressing.
    from .chat_slots import estimate_prompt_tokens

    prompt_tok = estimate_prompt_tokens(max(0, int(input_chars)))
    sized = 120.0 + prompt_tok / 30.0 + max(0, int(max_tokens)) / 25.0
    if ceiling > 0:
        sized = min(sized, float(ceiling))
    return round(sized, 1)


def research_call_timeout_sec(*, input_chars: int, max_tokens: int, ceiling: float = 0) -> float:
    # 3-wide Inkling on MainW: contended prefill ~43-52 tok/s, decode ~7 tok/s per slot.
    # Size with the same 30 tok/s prefill floor as writes, and 7 tok/s decode.
    from .chat_slots import estimate_prompt_tokens

    prompt_tok = estimate_prompt_tokens(max(0, int(input_chars)))
    sized = 120.0 + prompt_tok / 30.0 + max(0, int(max_tokens)) / 7.0
    if ceiling > 0:
        sized = min(sized, float(ceiling))
    return round(sized, 1)


def research_shard_timeout_sec() -> float:
    yaml_to = pipeline_timeout_sec("curate_research", default=300)
    worst = research_call_timeout_sec(
        input_chars=max(chat_slot_max_chars(), 1),
        max_tokens=pipeline_max_tokens("curate_research", default=2048),
    )
    floor = worst * 2.0 + 180.0
    if yaml_to >= 86400.0:
        return yaml_to
    return max(float(yaml_to), floor)


def research_final_timeout_sec(*, input_chars: int, max_tokens: int) -> float:
    yaml_to = float(pipeline_int("curate_research", "final_timeout_sec", 180))
    sized = research_call_timeout_sec(input_chars=input_chars, max_tokens=max_tokens)
    return max(yaml_to, sized)


def chat_http_retries(timeout_sec: float) -> int:
    """HTTP retries only for short blips. Long timeouts must not double wall-clock."""
    try:
        to = float(timeout_sec)
    except (TypeError, ValueError):
        return 0
    return 0 if to >= 180.0 else 1


_SYSTEM_VAULT_TOP_DIRS = frozenset(
    {
        "Raw",
        "Wiki",
        "Library",
        "Важно",
        "Hubs",
        "Bases",
        "Canvas",
        "Promotion",
        "Экспорты чатов",
        ".obsidian",
        ".trash",
        ".git",
    }
)


def _custom_families_path(vault: Path | None = None) -> Path:
    root = vault or vault_root()
    return root / "Raw" / "_machine" / "custom-families.json"


def _load_custom_families(vault: Path | None = None) -> list[str]:
    path = _custom_families_path(vault)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        items = data.get("families") or []
    elif isinstance(data, list):
        items = data
    else:
        return []
    return [str(x).strip() for x in items if str(x).strip()]


def _discover_vault_family_dirs(vault: Path | None = None) -> list[str]:
    root = vault or vault_root()
    if not root.is_dir():
        return []
    found: list[str] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        name = child.name
        if name.startswith(".") or name in _SYSTEM_VAULT_TOP_DIRS:
            continue
        if (child / "_Index.md").is_file() or any(child.glob("*.md")):
            found.append(name)
    return found


def vault_families() -> list[str]:
    """Existing vault family dirs + custom-families.json (+ optional YAML seed list)."""
    raw = yaml_get("vault", "families", default=None)
    base = (
        [str(x).strip() for x in raw if str(x).strip()]
        if isinstance(raw, list) and raw
        else list(DEFAULT_VAULT_FAMILIES)
    )
    merged: list[str] = []
    seen: set[str] = set()
    # Prefer discovered + custom first so organic Russian names win over empty YAML seeds.
    for name in [*_discover_vault_family_dirs(), *_load_custom_families(), *base]:
        key = name.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(key)
    return merged


def normalize_family_name(name: str) -> str:
    """Normalize family folder name: Russian + Latin tech terms, digits, hyphens."""
    raw = (name or "").strip()
    raw = raw.replace("_", "-")
    raw = re.sub(r"\s+", "-", raw)
    raw = re.sub(r"[^\w\-]+", "", raw, flags=re.UNICODE)
    raw = re.sub(r"-{2,}", "-", raw).strip("-")
    return raw


def discover_or_register_family(name: str, *, vault: Path | None = None) -> str:
    """Register a family folder (Russian + tech terms) + custom-families.json entry."""
    raw = normalize_family_name(name)
    if not raw or raw in _SYSTEM_VAULT_TOP_DIRS or raw.startswith("."):
        return "Идеи"
    if not re.match(r"^[A-Za-zА-Яа-яЁё][\w\-]{1,63}$", raw, flags=re.UNICODE):
        return "Идеи"
    if len(raw) < 2 or len(raw) > 64:
        return "Идеи"
    known = vault_families()
    if raw in known:
        root = vault or vault_root()
        _ensure_family_hub_files(root, raw)
        return raw
    root = vault or vault_root()
    family_dir = root / raw
    family_dir.mkdir(parents=True, exist_ok=True)
    _ensure_family_hub_files(root, raw)
    path = _custom_families_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_custom_families(root)
    if raw not in existing:
        existing.append(raw)
        path.write_text(
            json.dumps({"families": existing}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return raw


def _ensure_family_hub_files(vault: Path, family: str) -> None:
    family_dir = vault / family
    family_dir.mkdir(parents=True, exist_ok=True)
    index = family_dir / "_Index.md"
    if not index.is_file() or not index.read_text(encoding="utf-8", errors="replace").strip():
        index.write_text(
            f"---\ntitle: \"{family}\"\ntype: hub\nstatus: active\ntags:\n  - family\n  - hub\n---\n\n"
            f"# {family}\n\nДинамически зарегистрированная семья заметок.\n",
            encoding="utf-8",
        )
    home = family_dir / "_HOME.md"
    if not home.is_file() or not home.read_text(encoding="utf-8", errors="replace").strip():
        home.write_text(
            f"---\ntitle: \"{family}\"\ntype: hub\nstatus: active\ntags:\n  - family\n  - hub\n---\n\n"
            f"# {family}\n\nХаб семьи для курированных заметок.\n\n"
            f"## Недавнее (agent)\n\n",
            encoding="utf-8",
        )


def protected_folders() -> list[str]:
    raw = yaml_get("vault", "protected_folders", default=None)
    if isinstance(raw, list) and raw:
        return [str(x).strip() for x in raw if str(x).strip()]
    return list(DEFAULT_PROTECTED_FOLDERS)


def incoming_convert_setting(key: str, default: Any = None) -> Any:
    return yaml_get("vault", "incoming_convert", key, default=default)


def vault_rag_vec_index() -> str:
    """bruteforce (default) | faiss_ivf."""
    raw = env("VAULT_RAG_VEC_INDEX") or str(yaml_get("vault", "rag", "vec_index", default="bruteforce") or "")
    mid = raw.strip().lower() or "bruteforce"
    if mid in {"faiss", "faiss_ivf", "ivf", "e-means", "emeans"}:
        return "faiss_ivf"
    return "bruteforce"


def vault_rag_faiss_nlist() -> int:
    raw = env("VAULT_RAG_FAISS_NLIST") or str(yaml_get("vault", "rag", "faiss_nlist", default=0) or 0)
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def vault_rag_faiss_nprobe() -> int:
    raw = env("VAULT_RAG_FAISS_NPROBE") or str(yaml_get("vault", "rag", "faiss_nprobe", default=0) or 0)
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def vault_rag_faiss_min_vectors() -> int:
    raw = env("VAULT_RAG_FAISS_MIN_VECTORS") or str(
        yaml_get("vault", "rag", "faiss_min_vectors", default=512) or 512
    )
    try:
        return max(32, int(raw))
    except ValueError:
        return 512


def _provider_outage_int(env_key: str, *yaml_keys: str, default: int) -> int:
    raw = env(env_key)
    if not raw:
        raw = str(yaml_get("provider", *yaml_keys, default=default) or default)
    try:
        return int(raw)
    except ValueError:
        return default


def outage_burst_rounds() -> int:
    return max(1, _provider_outage_int("PROVIDER_OUTAGE_BURST_ROUNDS", "outage_burst_rounds", default=4))


def outage_burst_sleep_sec() -> float:
    raw = env("PROVIDER_OUTAGE_BURST_SLEEP_SEC") or str(
        yaml_get("provider", "outage_burst_sleep_sec", default=20) or 20
    )
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 20.0


def outage_dormant_ping_sec() -> float:
    raw = env("PROVIDER_OUTAGE_DORMANT_PING_SEC") or str(
        yaml_get("provider", "outage_dormant_ping_sec", default=300) or 300
    )
    try:
        return max(30.0, float(raw))
    except ValueError:
        return 300.0


def outage_fail_streak_to_dormant() -> int:
    return max(1, _provider_outage_int("PROVIDER_OUTAGE_FAIL_STREAK", "outage_fail_streak_to_dormant", default=2))


def outage_net_min_ok() -> int:
    return max(1, _provider_outage_int("PROVIDER_OUTAGE_NET_MIN_OK", "outage_net_min_ok", default=2))


DEFAULT_CONNECTIVITY_PROBES = [
    "https://cloudflare.com/cdn-cgi/trace",
    "https://www.google.com/generate_204",
    "https://dns.google/resolve?name=example.com&type=A",
    "https://api.github.com",
    "https://connectivitycheck.gstatic.com/generate_204",
]


def connectivity_probes() -> list[str]:
    raw = yaml_get("provider", "connectivity_probes", default=None)
    if isinstance(raw, list) and raw:
        return [str(x).strip() for x in raw if str(x).strip()][:8]
    return list(DEFAULT_CONNECTIVITY_PROBES)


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
        "family-review",
        "audio-ingest",
        "audio-loop",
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
    yaml_roots = yaml_get("vault", "allowed_roots", default=None)
    if isinstance(yaml_roots, list) and yaml_roots:
        return [Path(str(p)).expanduser().resolve() for p in yaml_roots if str(p).strip()]
    return [p.resolve() for p in DEFAULT_ROOTS]


def cwd() -> Path:
    default_cwd = str(allowed_roots()[0]) if allowed_roots() else str(Path.home())
    return Path(env("LOCAL_MINI_CWD", default_cwd)).expanduser().resolve()


_LOCALE_PACK_CACHE: dict[str, dict[str, Any]] = {}


def note_language() -> str:
    raw = (env("SECOND_BRAIN_NOTE_LANGUAGE") or "").strip().lower()
    if not raw:
        cfg = yaml_get("locale", "note_language", default="ru")
        raw = str(cfg or "ru").strip().lower()
    if raw in {"en", "english"}:
        return "en"
    return "ru"


def keep_product_names_original() -> bool:
    cfg = yaml_get("locale", "keep_product_names_original", default=True)
    return bool(cfg if cfg is not None else True)


def locale_pack(lang: str | None = None) -> dict[str, Any]:
    code = (lang or note_language()).strip().lower()
    if code not in {"ru", "en"}:
        code = "ru"
    cached = _LOCALE_PACK_CACHE.get(code)
    if cached is not None:
        return cached
    path = LOCALE_DIR / f"{code}.yaml"
    pack: dict[str, Any] = {}
    if path.is_file():
        try:
            import yaml

            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                pack = loaded
        except Exception:  # noqa: BLE001
            pack = {}
    if not pack and code != "ru":
        return locale_pack("ru")
    _LOCALE_PACK_CACHE[code] = pack
    return pack


def note_language_instruction(lang: str | None = None) -> str:
    pack = locale_pack(lang)
    text = str(pack.get("note_language_instruction") or "").strip()
    if text:
        return text
    if (lang or note_language()) == "en":
        return (
            "Write vault note / wiki page body in English. "
            "Keep product names and commands in original spelling. "
            "Keep required ## / ### heading strings EXACTLY as provided."
        )
    return (
        "Write vault note / wiki page body in Russian. "
        "Keep product names and commands in original English spelling. "
        "Keep required ## / ### heading strings EXACTLY as provided."
    )


def required_wiki_headings(kind: str, lang: str | None = None) -> list[str]:
    pack = locale_pack(lang)
    wiki = pack.get("wiki") if isinstance(pack.get("wiki"), dict) else {}
    key = (kind or "term").strip().lower()
    if key not in {"technology", "concept", "term"}:
        key = "term"
    headings = wiki.get(key) if isinstance(wiki, dict) else None
    if isinstance(headings, list) and headings:
        return [str(h) for h in headings]
    # Hard fallback matching historic Russian schema
    fallback = {
        "technology": [
            "## Что это",
            "## Зачем встречается во втором мозге",
            "## Как скачать / поставить",
            "## Как использовать",
            "## Ограничения и частые ловушки",
            "## Связанные заметки",
            "## Источники",
        ],
        "concept": [
            "## Что это за класс/жанр/абстракция",
            "## Признаки и границы",
            "## Зачем встречается во втором мозге",
            "## Типичные соседние понятия",
            "## Связанные заметки",
            "## Источники",
        ],
        "term": [
            "## Определение",
            "## Контекст во втором мозге",
            "## Как отличить от соседних терминов",
            "## Где применяется",
            "## Связанные заметки",
            "## Источники",
        ],
    }
    return list(fallback[key])


def required_thought_headings(lang: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    pack = locale_pack(lang)
    thought = pack.get("thought") if isinstance(pack.get("thought"), dict) else {}
    h2 = thought.get("h2") if isinstance(thought, dict) else None
    h3 = thought.get("h3") if isinstance(thought, dict) else None
    if isinstance(h2, list) and h2 and isinstance(h3, list) and h3:
        return tuple(str(x) for x in h2), tuple(str(x) for x in h3)
    return (
        ("## Задача", "## Вывод", "## Разбор", "## Ход", "## Источники"),
        ("### Заметки", "### Web"),
    )


def wiki_locale_labels(lang: str | None = None) -> dict[str, str]:
    pack = locale_pack(lang)
    wiki = pack.get("wiki") if isinstance(pack.get("wiki"), dict) else {}
    labels = pack.get("labels") if isinstance(pack.get("labels"), dict) else {}
    return {
        "sources_h2": str((wiki or {}).get("sources_h2") or "## Источники"),
        "sources_vault": str((wiki or {}).get("sources_vault") or "### Vault"),
        "sources_web": str((wiki or {}).get("sources_web") or "### Web"),
        "related_h2": str((wiki or {}).get("related_h2") or "## Связанные заметки"),
        "no_verified_url": str(
            (wiki or {}).get("no_verified_url")
            or (labels or {}).get("empty_web")
            or "нет проверенного URL"
        ),
        "notes_sub": str((labels or {}).get("notes_sub") or "### Заметки"),
        "vault_sub": str((labels or {}).get("vault_sub") or "### Vault"),
        "web_sub": str((labels or {}).get("web_sub") or "### Web"),
    }


def thought_locale_labels(lang: str | None = None) -> dict[str, str]:
    pack = locale_pack(lang)
    thought = pack.get("thought") if isinstance(pack.get("thought"), dict) else {}
    labels = pack.get("labels") if isinstance(pack.get("labels"), dict) else {}
    return {
        "sources_h2": str((thought or {}).get("sources_h2") or "## Источники"),
        "task_h2": str((thought or {}).get("task_h2") or "## Задача"),
        "analysis_h2": str((thought or {}).get("analysis_h2") or "## Разбор"),
        "notes_sub": str((labels or {}).get("notes_sub") or "### Заметки"),
        "web_sub": str((labels or {}).get("web_sub") or "### Web"),
    }


def wiki_headings_block(kind: str, lang: str | None = None) -> str:
    return "\n".join(required_wiki_headings(kind, lang))


def maintain_max_delete_batch() -> int:
    raw = (env("SECOND_BRAIN_MAINTAIN_MAX_DELETE_BATCH") or "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    cfg = yaml_get("maintain", "max_delete_batch", default=50)
    try:
        return max(1, int(cfg))
    except (TypeError, ValueError):
        return 50


def wiki_provenance_min_ratio() -> float:
    raw = env("SECOND_BRAIN_WIKI_PROVENANCE_MIN_RATIO")
    if not raw:
        raw = str(yaml_get("wiki", "provenance_min_ratio", default=0.2))
    try:
        return min(1.0, max(0.0, float(raw)))
    except ValueError:
        return 0.2


def thought_headings_block(lang: str | None = None) -> str:
    h2, h3 = required_thought_headings(lang)
    return "\n".join([*h2, *h3])


def prompt_template_vars() -> dict[str, str]:
    kind = "term"
    labels = wiki_locale_labels()
    return {
        "decision_model": decision_model(),
        "tools_model": agent_model(),
        "agent_model": agent_model(),
        "vision_model": vision_model(),
        "coder_model": coder_model(),
        "validator_model": vision_validator_model(),
        "stt_model": stt_model(),
        "note_language": note_language(),
        "note_language_instruction": note_language_instruction(),
        "wiki_headings_block": wiki_headings_block(kind),
        "thought_headings_block": thought_headings_block(),
        "wiki_sources_h2": labels["sources_h2"],
        "wiki_no_verified_url": labels["no_verified_url"],
    }


def format_prompt(text: str, *, extra: dict[str, str] | None = None) -> str:
    """Replace known `{decision_model}`-style placeholders without touching JSON braces."""
    if not text or "{" not in text:
        return text
    vars_map = prompt_template_vars()
    if extra:
        vars_map.update({k: str(v) for k, v in extra.items()})
    out = text
    for key, val in vars_map.items():
        out = out.replace("{" + key + "}", val)
    return out


def load_prompt(name: str, fallback: str = "", *, extra: dict[str, str] | None = None) -> str:
    path = PROMPTS_DIR / name
    if path.exists():
        return format_prompt(path.read_text(encoding="utf-8").strip(), extra=extra)
    return format_prompt(fallback.strip(), extra=extra)

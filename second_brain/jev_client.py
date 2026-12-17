"""Local OpenJev-2 client via llama-swap /v1/chat/completions (letter protocol).

Legacy TypeSafe /v1/systemone remains available as JEV_MODE=systemone.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Iterator

log = logging.getLogger(__name__)

_allow_swap_depth = 0


@contextmanager
def allowing_vram_swap() -> Iterator[None]:
    """Enable ask_many mid-batch after ModelBroker rotated to openjev."""
    global _allow_swap_depth
    _allow_swap_depth += 1
    try:
        yield
    finally:
        _allow_swap_depth -= 1

_LETTER_RE = re.compile(r"\b([A-Da-d])\b")
_LETTER_ONLY_RE = re.compile(r"^\s*([A-Da-d])\b")

NOUL_LETTER_VALUES = {
    "A": 1.0,
    "B": 0.75,
    "C": 0.25,
    "D": 0.0,
}


def jev_enabled() -> bool:
    env_raw = os.environ.get("JEV_ENABLED", "").strip().lower()
    if env_raw in {"1", "true", "yes", "on"}:
        return True
    if env_raw in {"0", "false", "no", "off"}:
        return False
    try:
        from . import config

        val = config.yaml_get("jev", "enabled", default=True)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in {"1", "true", "yes", "on"}
    except Exception:  # noqa: BLE001
        return True


def jev_mode() -> str:
    raw = (os.environ.get("JEV_MODE") or "").strip().lower()
    if raw in {"systemone", "chat", "chat_completions"}:
        return "systemone" if raw == "systemone" else "chat_completions"
    try:
        from . import config

        val = str(config.yaml_get("jev", "mode", default="chat_completions") or "chat_completions").strip().lower()
        if val == "systemone":
            return "systemone"
    except Exception:  # noqa: BLE001
        pass
    return "chat_completions"


def _api_key() -> str:
    key = (
        os.environ.get("TYPESAFE_API_KEY")
        or os.environ.get("AI_GATEWAY_API_KEY")
        or os.environ.get("JEV_API_KEY")
        or ""
    ).strip()
    if key:
        return key
    try:
        from . import config

        return (config.api_key() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _base_url_systemone() -> str:
    return (os.environ.get("JEV_BASE_URL") or "https://api.typesafe.ai/v1/systemone").strip().rstrip("/")


def _chat_base_url() -> str:
    override = (os.environ.get("JEV_CHAT_BASE_URL") or os.environ.get("JEV_BASE_URL") or "").strip().rstrip("/")
    if override and not override.endswith("/systemone"):
        if override.endswith("/v1"):
            return override
        if override.endswith("/chat/completions"):
            return override[: -len("/chat/completions")]
        return override
    try:
        from . import config

        base = (config.api_base() or "").strip().rstrip("/")
        return base
    except Exception:  # noqa: BLE001
        return "http://127.0.0.1:9292/v1"


def _model() -> str:
    try:
        from . import config

        return config.jev_model()
    except Exception:  # noqa: BLE001
        return (os.environ.get("JEV_MODEL") or "jev").strip() or "jev"


def _max_tokens() -> int:
    raw = os.environ.get("JEV_MAX_TOKENS", "").strip()
    if raw:
        try:
            return max(1, min(16, int(raw)))
        except ValueError:
            pass
    try:
        from . import config

        val = config.yaml_get("jev", "max_tokens", default=4)
        return max(1, min(16, int(val or 4)))
    except Exception:  # noqa: BLE001
        return 4


def _timeout_sec() -> int:
    raw = os.environ.get("JEV_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(5, int(raw))
        except ValueError:
            pass
    try:
        from . import config

        val = config.yaml_get("jev", "timeout_sec", default=180)
        return max(5, int(val or 180))
    except Exception:  # noqa: BLE001
        return 180


def _post_retries() -> int:
    raw = os.environ.get("JEV_POST_RETRIES", "").strip()
    if raw:
        try:
            return max(1, min(6, int(raw)))
        except ValueError:
            pass
    try:
        from . import config

        val = config.yaml_get("jev", "post_retries", default=3)
        return max(1, min(6, int(val or 3)))
    except Exception:  # noqa: BLE001
        return 3


def parse_letter_answer(text: str) -> str | None:
    raw = (text or "").strip()
    if not raw:
        return None
    m = _LETTER_ONLY_RE.match(raw)
    if m:
        return m.group(1).upper()
    m = _LETTER_RE.search(raw)
    if m:
        return m.group(1).upper()
    return None


def _letters_for_count(n: int) -> list[str]:
    return [chr(ord("A") + i) for i in range(max(0, min(26, n)))]


def _format_choice_prompt(qid: str, q: dict[str, Any]) -> tuple[str, dict[str, str]]:
    criteria = q.get("criteria") or {}
    if isinstance(criteria, dict):
        keys = list(criteria.keys())
        items = [(k, str(criteria[k])) for k in keys]
    elif isinstance(criteria, list):
        items = [(str(i), str(v)) for i, v in enumerate(criteria)]
    else:
        items = []
    letters = _letters_for_count(len(items))
    mapping = {letters[i]: items[i][0] for i in range(len(letters))}
    lines = [
        f"Question id: {qid}",
        f"Type: choice",
        str(q.get("instructions") or "").strip(),
        "Options:",
    ]
    for i, letter in enumerate(letters):
        lines.append(f"{letter}) {items[i][0]} — {items[i][1]}")
    lines.append("Answer with ONLY one letter.")
    return "\n".join(lines), mapping


def _format_score_prompt(qid: str, q: dict[str, Any]) -> tuple[str, dict[str, str]]:
    criteria = q.get("criteria") or []
    if isinstance(criteria, dict):
        items = [str(criteria[k]) for k in criteria.keys()]
    else:
        items = [str(x) for x in (criteria or [])]
    if not items:
        items = ["0", "1", "2", "3"]
    # Cap/pad to 4 levels 0..3 for letter protocol.
    while len(items) < 4:
        items.append(f"level {len(items)}")
    items = items[:4]
    letters = _letters_for_count(4)
    mapping = {letters[i]: str(i) for i in range(4)}
    lines = [
        f"Question id: {qid}",
        "Type: score (0..3)",
        str(q.get("instructions") or "").strip(),
        "Levels:",
    ]
    for i, letter in enumerate(letters):
        lines.append(f"{letter}) {i} — {items[i]}")
    lines.append("Answer with ONLY one letter.")
    return "\n".join(lines), mapping


def _format_noul_prompt(qid: str, q: dict[str, Any]) -> tuple[str, dict[str, str]]:
    criteria = q.get("criteria") if isinstance(q.get("criteria"), dict) else {}
    yes = str((criteria or {}).get("true") or "Yes / true")
    no = str((criteria or {}).get("false") or "No / false")
    mapping = {"A": "1.0", "B": "0.75", "C": "0.25", "D": "0.0"}
    lines = [
        f"Question id: {qid}",
        "Type: noul (confidence)",
        str(q.get("instructions") or "").strip(),
        "Options:",
        f"A) Definitely yes — {yes}",
        f"B) Probably yes — {yes}",
        f"C) Probably no — {no}",
        f"D) Definitely no — {no}",
        "Answer with ONLY one letter.",
    ]
    return "\n".join(lines), mapping


def _decode_answer(qtype: str, letter: str | None, mapping: dict[str, str]) -> dict[str, Any]:
    if not letter or letter not in mapping:
        if qtype == "choice":
            return {"choice": None, "confidence": 0.0, "probabilities": {}}
        if qtype == "score":
            return {"score": None, "confidence": 0.0, "probabilities": {}}
        return {"noul": None, "confidence": 0.0}
    mapped = mapping[letter]
    if qtype == "choice":
        return {"choice": mapped, "confidence": 1.0, "probabilities": {mapped: 1.0}}
    if qtype == "score":
        try:
            score = float(mapped)
        except ValueError:
            score = float(ord(letter) - ord("A"))
        return {"score": score, "confidence": 1.0, "probabilities": {str(int(score)): 1.0}}
    noul = NOUL_LETTER_VALUES.get(letter, 0.0)
    return {"noul": noul, "confidence": 1.0}


def _request_headers(base: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        from . import config

        for k, v in (config._omlx_request_headers(base) or {}).items():
            if v:
                hdrs[str(k)] = str(v)
    except Exception:  # noqa: BLE001
        if "ngrok" in (base or "").lower():
            hdrs["ngrok-skip-browser-warning"] = "true"
        key = _api_key()
        if key and "Authorization" not in hdrs:
            hdrs["Authorization"] = f"Bearer {key}"
    if extra:
        hdrs.update({k: v for k, v in extra.items() if v})
    if "Authorization" not in hdrs:
        key = _api_key()
        if key:
            hdrs["Authorization"] = f"Bearer {key}"
    if "ngrok" in (base or "").lower():
        hdrs.setdefault("ngrok-skip-browser-warning", "true")
    return hdrs


def _post_json(url: str, payload: dict[str, Any], *, timeout: int, headers: dict[str, str] | None = None) -> dict[str, Any]:
    import time

    data = json.dumps(payload).encode("utf-8")
    base_hint = url.rsplit("/chat/completions", 1)[0] if "/chat/completions" in url else url
    hdrs = _request_headers(base_hint, headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    last_exc: Exception | None = None
    attempts = _post_retries()
    t0 = time.monotonic()
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out = json.loads(resp.read().decode("utf-8"))
                wall_ms = (time.monotonic() - t0) * 1000
                log.info(
                    "[jev] POST ok attempt=%s/%s wall_ms=%.0f timeout=%s model=%s",
                    attempt + 1,
                    attempts,
                    wall_ms,
                    timeout,
                    (payload.get("model") if isinstance(payload, dict) else "") or "",
                )
                try:
                    usage = out.get("usage") if isinstance(out, dict) else None
                    if isinstance(usage, dict):
                        from .llm_usage import record_usage_row
                        from .mainw_forensics import snapshot_call_context

                        snap = snapshot_call_context()
                        record_usage_row(
                            model=str((payload.get("model") if isinstance(payload, dict) else "") or "openjev-2"),
                            phase=str(snap.get("phase") or "jev"),
                            command=str(snap.get("command") or "jev"),
                            prompt_tokens=int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
                            completion_tokens=int(
                                usage.get("completion_tokens") or usage.get("output_tokens") or 0
                            ),
                            total_tokens=int(usage.get("total_tokens") or 0),
                            wall_ms=int(wall_ms),
                            extra={"source": "jev"},
                        )
                except Exception:  # noqa: BLE001
                    pass
                return out
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"Jev HTTP {exc.code}: {detail or exc.reason}") from exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            msg = str(exc).lower()
            sslish = "ssl" in msg or "eof" in msg or "timed out" in msg or "connection" in msg
            if attempt + 1 < attempts and sslish:
                log.warning(
                    "Jev POST retry after transport error attempt=%s/%s wall_ms=%.0f: %s",
                    attempt + 1,
                    attempts,
                    (time.monotonic() - t0) * 1000,
                    exc,
                )
                time.sleep(min(8.0, 1.5 * (attempt + 1)))
                continue
            raise
    raise RuntimeError(f"Jev POST failed: {last_exc}")


def _extract_chat_text(resp: dict[str, Any]) -> str:
    choices = resp.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            bits = []
            for part in content:
                if isinstance(part, dict) and part.get("text"):
                    bits.append(str(part["text"]))
                else:
                    bits.append(str(part))
            return "\n".join(bits)
    text = choices[0].get("text") if isinstance(choices[0], dict) else ""
    return str(text or "")


def _ask_one_chat(
    *,
    state: str,
    qid: str,
    q: dict[str, Any],
    model: str,
    timeout: int,
) -> dict[str, Any]:
    qtype = str(q.get("type") or "choice").strip().lower()
    if qtype == "score":
        prompt, mapping = _format_score_prompt(qid, q)
    elif qtype == "noul":
        prompt, mapping = _format_noul_prompt(qid, q)
    else:
        qtype = "choice"
        prompt, mapping = _format_choice_prompt(qid, q)

    base = _chat_base_url()
    url = f"{base.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": _max_tokens(),
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are OpenJev, a precise classifier. "
                    "Read STATE carefully. Answer each question with a single letter only."
                ),
            },
            {
                "role": "user",
                "content": f"STATE:\n{state}\n\n{prompt}",
            },
        ],
    }
    resp = _post_json(url, payload, timeout=timeout)
    text = _extract_chat_text(resp)
    letter = parse_letter_answer(text)
    decoded = _decode_answer(qtype, letter, mapping)
    decoded["raw_text"] = text
    decoded["letter"] = letter
    return decoded


def _ask_via_chat_completions(
    state: str,
    questions: dict[str, Any],
    *,
    timeout: int = 60,
    allow_swap: bool = False,
) -> dict[str, Any]:
    model = _model()
    # Inline ask never cold-loads openjev (empty VRAM during plan would steal the slot).
    # Exclusive batches use allowing_vram_swap() after ModelBroker.rotate_to(openjev).
    if not allow_swap and not jev_can_run_without_thrash(allow_if_unloaded=False):
        log.warning(
            "Jev chat skipped (not ready): openjev not in VRAM — use broker.run_jev_batch "
            "(refuses cold-start during plan/inkling)"
        )
        return {
            "answers": {},
            "model": model,
            "mode": "chat_completions",
            "skipped": "jev_not_ready",
        }
    answers: dict[str, Any] = {}
    # Keep STATE text identical across questions so llama.cpp can reuse KV prefix.
    state_s = (state or "").strip()
    for qid, q in (questions or {}).items():
        if not isinstance(q, dict):
            continue
        try:
            answers[str(qid)] = _ask_one_chat(
                state=state_s,
                qid=str(qid),
                q=q,
                model=model,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Jev chat question %s failed: %s", qid, exc)
            answers[str(qid)] = {"error": str(exc)}
    return {"answers": answers, "model": model, "mode": "chat_completions"}


def system_one(
    state: str,
    questions: dict[str, Any],
    *,
    timeout: int | None = None,
    allow_swap: bool = False,
) -> dict[str, Any]:
    """Ask JEV. Default: local chat_completions letter protocol. Optional: systemone."""
    if not jev_enabled():
        return {"disabled": True, "answers": {}, "model": _model()}
    to = int(timeout) if timeout is not None else _timeout_sec()
    mode = jev_mode()
    if mode == "chat_completions":
        return _ask_via_chat_completions(state, questions, timeout=to, allow_swap=allow_swap)

    key = _api_key()
    if not key:
        log.warning("JEV systemone mode but no API key — treating as disabled")
        return {"disabled": True, "answers": {}, "model": _model(), "warning": "missing_api_key"}

    payload = {"model": _model(), "state": state, "questions": questions}
    return _post_json(
        _base_url_systemone(),
        payload,
        timeout=to,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )


def choice(state: str, question_id: str, instructions: str, criteria: dict[str, str]) -> dict[str, Any]:
    resp = system_one(
        state,
        {question_id: {"type": "choice", "instructions": instructions, "criteria": criteria}},
    )
    if resp.get("disabled"):
        return {"disabled": True, "choice": None, "confidence": 0.0, "probabilities": {}}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {
        "choice": ans.get("choice"),
        "confidence": float(ans.get("confidence") or 0.0),
        "probabilities": ans.get("probabilities") or {},
        "raw": ans,
    }


def score(state: str, question_id: str, instructions: str, criteria: list[str]) -> dict[str, Any]:
    resp = system_one(
        state,
        {question_id: {"type": "score", "instructions": instructions, "criteria": criteria}},
    )
    if resp.get("disabled"):
        return {"disabled": True, "score": None, "confidence": 0.0, "probabilities": {}}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {
        "score": ans.get("score"),
        "confidence": float(ans.get("confidence") or 0.0),
        "probabilities": ans.get("probabilities") or {},
        "raw": ans,
    }


def noul(
    state: str,
    question_id: str,
    instructions: str,
    criteria: dict[str, str] | None = None,
) -> dict[str, Any]:
    q: dict[str, Any] = {"type": "noul", "instructions": instructions}
    if criteria:
        q["criteria"] = criteria
    resp = system_one(state, {question_id: q})
    if resp.get("disabled"):
        return {"disabled": True, "noul": None}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {"noul": ans.get("noul"), "raw": ans}


def ask_many(
    state: str,
    questions: dict[str, Any],
    *,
    allow_swap: bool = False,
) -> dict[str, Any]:
    """Batch multiple questions (shared STATE prefix for KV reuse).

    Default refuses mid-phase VRAM thrash (inkling/qwen loaded). Pass allow_swap=True
    or use allowing_vram_swap() after ModelBroker.rotate_to(openjev) / run_jev_batch.
    """
    return system_one(
        state,
        questions,
        allow_swap=bool(allow_swap or _allow_swap_depth > 0),
    )


def jev_can_run_without_thrash(*, allow_if_unloaded: bool = False) -> bool:
    """True if calling JEV now will not unload another heavy model from VRAM."""
    if not jev_enabled():
        return False
    try:
        from . import config
        from .omlx_models import model_is_ready

        mid = config.jev_model()
        status = model_is_ready(mid)
        if status.get("ok") and status.get("ready"):
            return True
        if allow_if_unloaded:
            others = list(status.get("others") or []) if status.get("ok") else []
            return len(others) == 0
        return False
    except Exception:  # noqa: BLE001
        return bool(allow_if_unloaded)


def run_with_optional_broker(fn: Callable[[], Any], *, broker: Any | None = None, force_phase: bool = False) -> Any:
    """Run fn immediately if JEV already loaded; else rotate via broker when provided."""
    if broker is not None and (force_phase or not jev_can_run_without_thrash(allow_if_unloaded=True)):
        return broker.run_jev_batch(fn)
    return fn()

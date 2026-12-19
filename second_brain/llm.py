"""Shared ChatOpenAI construction (ngrok headers, api_base fallback, reasoning helpers)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, TypeVar

from langchain_openai import ChatOpenAI

from . import config
from .llm_usage import record_response_usage
from .mainw_forensics import forensics_active, get_forensics_callbacks, set_call_context

THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
THINK_CAPTURE_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)

_TRANSIENT_STATUS = frozenset({500, 502, 503, 504})
_TRANSIENT_NAMES = frozenset({"APIConnectionError", "ConnectError", "RemoteProtocolError"})
_T = TypeVar("_T")


def is_transient_upstream_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in _TRANSIENT_STATUS or type(exc).__name__ in _TRANSIENT_NAMES


def call_with_upstream_retry(fn: Callable[[], _T], *, phase: str, attempts: int = 2) -> _T:
    # Read timeouts are not retried: llama-server keeps prefilling the abandoned prompt.
    # 5xx / connection errors mean the slot was already killed (slot-watchdog, ZT blip), so one retry is safe.
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if attempt >= attempts or not is_transient_upstream_error(exc):
                raise
            logging.warning(
                "[llm] transient upstream error phase=%s attempt=%s/%s: %s", phase, attempt, attempts, exc
            )
            config.invalidate_api_base_cache()
            deadline = time.monotonic() + 180.0
            while time.monotonic() < deadline:
                if config.probe_api_base(config.api_base(), timeout=8.0):
                    break
                time.sleep(10.0)
    raise AssertionError("unreachable")


def invoke_with_upstream_retry(chat: Any, msgs: list[Any], *, phase: str, attempts: int = 2) -> Any:
    return call_with_upstream_retry(lambda: chat.invoke(msgs), phase=phase, attempts=attempts)


def _is_inkling_model(model: str) -> bool:
    mid = (model or "").strip().casefold()
    if not mid:
        return False
    if "inkling" in mid:
        return True
    # Single-model mode points the tools role at Qwen; it keeps the enable_thinking template.
    if "qwen" in mid:
        return False
    agent = (config.agent_model() or "").strip().casefold()
    return bool(agent and (agent == mid or agent in mid or mid in agent))


REASONING_LEVELS = ("off", "low", "medium", "high")


def reasoning_chat_template_kwargs(model: str, level: str) -> dict[str, Any]:
    lvl = (level or "off").strip().lower()
    if lvl not in REASONING_LEVELS:
        lvl = "medium"
    # Inkling chat template: reasoning_effort only (no enable_thinking).
    # Qwen/others: enable_thinking boolean, no graded effort.
    if _is_inkling_model(model):
        return {"reasoning_effort": "none" if lvl == "off" else lvl}
    return {"enable_thinking": lvl != "off"}


def _thinking_chat_template_kwargs(model: str, *, thinking: bool) -> dict[str, Any]:
    return reasoning_chat_template_kwargs(model, "medium" if thinking else "off")


def openai_client_kwargs(
    *,
    model: str = "",
    base_url: str = "",
    api_key: str = "",
    thinking: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    base = (base_url or config.api_base()).strip()
    key = (api_key or config.api_key() or "local").strip()
    kw: dict[str, Any] = {
        "api_key": key,
        "base_url": base,
    }
    if "ngrok" in base.lower():
        kw["default_headers"] = {"ngrok-skip-browser-warning": "1"}
    if "extra_body" not in extra:
        kw["extra_body"] = {
            "chat_template_kwargs": _thinking_chat_template_kwargs(model, thinking=thinking)
        }
    # Always attach MainW crash forensics (fsync begin before HTTP returns)
    cbs = list(extra.pop("callbacks", None) or [])
    for cb in get_forensics_callbacks():
        if cb not in cbs:
            cbs.append(cb)
    if cbs:
        kw["callbacks"] = cbs
    if extra.get("max_tokens") is not None:
        set_call_context(max_tokens=extra.get("max_tokens"))
    kw.update(extra)
    return kw


def extract_reasoning_text(resp: Any) -> str:
    """Pull interleaved thinking / reasoning separately from final content."""
    ak = getattr(resp, "additional_kwargs", None) or {}
    for key in ("reasoning_content", "reasoning"):
        v = ak.get(key)
        if v and str(v).strip():
            return str(v).strip()
    rm = getattr(resp, "response_metadata", None) or {}
    body = rm.get("body") if isinstance(rm.get("body"), dict) else {}
    msg = (body.get("choices") or [{}])[0].get("message") or {}
    for key in ("reasoning_content", "reasoning"):
        v = msg.get(key)
        if v and str(v).strip():
            return str(v).strip()
    raw = resp.content if isinstance(getattr(resp, "content", None), str) else str(getattr(resp, "content", "") or "")
    parts = [m.group(1).strip() for m in THINK_CAPTURE_RE.finditer(raw) if m.group(1).strip()]
    if parts:
        return "\n\n".join(parts)
    return ""


def finish_reason_of(resp: Any) -> str:
    rm = getattr(resp, "response_metadata", None) or {}
    for key in ("finish_reason", "stop_reason"):
        v = rm.get(key)
        if v:
            return str(v).strip().lower()
    body = rm.get("body") if isinstance(rm.get("body"), dict) else {}
    choice = (body.get("choices") or [{}])[0]
    for key in ("finish_reason", "stop_reason"):
        v = choice.get(key)
        if v:
            return str(v).strip().lower()
    return ""


def make_chat_openai(model: str, *, thinking: bool = False, **extra: Any) -> ChatOpenAI:
    mid = model.strip()
    return ChatOpenAI(
        model=mid,
        **openai_client_kwargs(model=mid, thinking=thinking, **extra),
    )


def make_planner_chat_openai(
    model: str,
    *,
    base_url: str = "",
    api_key: str = "",
    thinking: bool = False,
    **extra: Any,
) -> ChatOpenAI:
    mid = model.strip()
    return ChatOpenAI(
        model=mid,
        **openai_client_kwargs(
            model=mid,
            base_url=base_url or config.planner_api_base() or config.api_base(),
            api_key=api_key or config.planner_api_key(),
            thinking=thinking,
            **extra,
        ),
    )


def extract_message_text(
    resp: Any,
    *,
    model: str = "",
    phase: str = "",
    command: str = "",
    record_usage: bool = True,
) -> str:
    """Extract clean text from AIMessage when model uses content or reasoning_content."""
    if phase or command:
        set_call_context(phase=phase, command=command)
    # When forensics callbacks are active they already write the usage ledger (with wall_ms).
    if record_usage and not forensics_active():
        mid = (model or "").strip()
        if not mid:
            mid = str((getattr(resp, "response_metadata", None) or {}).get("model_name") or "")
        record_response_usage(resp, model=mid, phase=phase, command=command)
    content = getattr(resp, "content", None)
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("content") or ""
                if text:
                    parts.append(str(text))
            else:
                text = getattr(block, "text", None)
                if text:
                    parts.append(str(text))
        raw = "\n".join(parts)
    else:
        raw = str(content or "")
    raw = THINK_TAG_RE.sub("", raw).strip()
    if raw:
        return raw
    ak = getattr(resp, "additional_kwargs", None) or {}
    for key in ("reasoning_content", "reasoning"):
        v = ak.get(key)
        if v and str(v).strip():
            return str(v).strip()
    rm = getattr(resp, "response_metadata", None) or {}
    body = rm.get("body") if isinstance(rm.get("body"), dict) else {}
    msg = (body.get("choices") or [{}])[0].get("message") or {}
    for key in ("content", "reasoning_content", "reasoning"):
        v = msg.get(key)
        if v and str(v).strip():
            return THINK_TAG_RE.sub("", str(v)).strip()
    return raw

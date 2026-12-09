from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage, convert_to_messages, convert_to_openai_messages

log = logging.getLogger(__name__)

THINK_STRIP_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def headroom_enabled() -> bool:
    from . import config

    return config.headroom_enabled_default()


def headroom_model_limit() -> int:
    from . import config

    return config.headroom_model_limit_default()


def compute_dynamic_output_limit(
    requested_max_tokens: int,
    *,
    input_tokens: int,
    context_limit: int | None = None,
    headroom_ratio: float = 0.01,
    min_output_tokens: int = 1024,
    max_output_cap: int = 32768,
) -> int:
    """OpenCode-style room = floor(context * (1 - headroom)) - input, then clamp."""
    ctx = int(context_limit if context_limit is not None else headroom_model_limit())
    req = max(1, int(requested_max_tokens or 0))
    room = int(ctx * (1.0 - float(headroom_ratio))) - int(float(input_tokens) * 1.10)
    desired = max(req, int(min_output_tokens))
    return max(int(min_output_tokens), min(desired, max(1, room), int(max_output_cap)))


def _content_hash(content: Any) -> str:
    raw = content if isinstance(content, str) else str(content or "")
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def gc_turn_messages(messages: list[Any], *, protect_recent: int = 4) -> list[Any]:
    """In-turn GC: duplicate tool outputs, stale TOOL_ERRORs, old <think> blocks."""
    if not messages:
        return messages
    protect = max(1, int(protect_recent))
    cutoff = max(0, len(messages) - protect)
    seen_tool: dict[str, int] = {}
    out: list[Any] = list(messages)

    # Pass 1: mark duplicate tool payloads (keep newest)
    for idx in range(len(out) - 1, -1, -1):
        m = out[idx]
        if not isinstance(m, ToolMessage):
            continue
        key = f"{getattr(m, 'name', '') or ''}:{_content_hash(m.content)}"
        if key in seen_tool:
            if idx < cutoff:
                out[idx] = ToolMessage(
                    content="[GC: duplicate tool output superseded]",
                    tool_call_id=str(getattr(m, "tool_call_id", "") or "gc"),
                    name=getattr(m, "name", None),
                )
        else:
            seen_tool[key] = idx

    # Pass 2: stale TOOL_ERROR tombstones + strip old think tags
    cleaned: list[Any] = []
    for idx, m in enumerate(out):
        if isinstance(m, ToolMessage) and idx < cutoff:
            content = m.content if isinstance(m.content, str) else str(m.content or "")
            if content.startswith("TOOL_ERROR"):
                cleaned.append(
                    ToolMessage(
                        content="[GC: resolved tool error]",
                        tool_call_id=str(getattr(m, "tool_call_id", "") or "gc"),
                        name=getattr(m, "name", None),
                    )
                )
                continue
        if isinstance(m, AIMessage) and idx < cutoff:
            content = m.content if isinstance(m.content, str) else None
            if isinstance(content, str) and "<think>" in content.lower():
                new_c = THINK_STRIP_RE.sub("", content).strip()
                if new_c != content:
                    m = m.model_copy(update={"content": new_c})
        cleaned.append(m)
    return cleaned


def _ensure_offline() -> None:
    if "HEADROOM_OFFLINE" not in os.environ:
        os.environ["HEADROOM_OFFLINE"] = "1"


def _headroom_offline() -> bool:
    raw = (os.environ.get("HEADROOM_OFFLINE") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _log_compress(tokens_before: int, tokens_after: int, *, model: str) -> None:
    try:
        from .mainw_forensics import log_event

        log_event(
            "headroom_compress",
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            model=model,
            saved=max(0, tokens_before - tokens_after),
        )
    except Exception:  # noqa: BLE001
        pass
    if tokens_before != tokens_after:
        log.info(
            "[headroom] compress %s -> %s tokens (model=%s)",
            tokens_before,
            tokens_after,
            model,
        )


def headroom_mode() -> str:
    from . import config

    return config.headroom_mode_default()


def compress_openai_messages(
    messages: list[dict[str, Any]],
    *,
    model: str = "",
    model_limit: int | None = None,
    protect_recent: int = 4,
    mode: str | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """In-process headroom compress. Returns (messages, tokens_before, tokens_after)."""
    _ensure_offline()
    limit = model_limit if model_limit is not None else headroom_model_limit()
    from headroom import compress

    use_mode = (mode or headroom_mode()).strip().lower() or "agent"
    protect = max(1, int(protect_recent))
    mid = model or "gpt-4o"
    result = compress(
        messages,
        model=mid,
        model_limit=limit,
        mode=use_mode,
        protect_recent=protect,
    )
    before = int(getattr(result, "tokens_before", 0) or 0)
    after = int(getattr(result, "tokens_after", 0) or 0)
    out = list(result.messages or messages)

    has_tool_history = any(
        isinstance(m, dict) and (m.get("role") == "tool" or bool(m.get("tool_calls")))
        for m in messages
    )
    saved_pct = ((before - after) / float(before) * 100.0) if before > 0 else 0.0
    before_chars = sum(
        len(str(m.get("content") or "")) for m in out if isinstance(m, dict)
    )

    if has_tool_history:
        if saved_pct < 5.0 and before_chars > int(limit * 4 * 0.45):
            cutoff = max(0, len(out) - protect)
            chars_saved = 0
            compacted_out: list[dict[str, Any]] = []
            for idx, m in enumerate(out):
                if (
                    idx < cutoff
                    and isinstance(m, dict)
                    and m.get("role") == "tool"
                    and isinstance(m.get("content"), str)
                    and len(m["content"]) > 2400
                ):
                    raw_c = m["content"]
                    new_c = (
                        raw_c[:1400]
                        + "\n...[tool output compacted]...\n"
                        + raw_c[-600:]
                    )
                    chars_saved += max(0, len(raw_c) - len(new_c))
                    compacted_out.append({**m, "content": new_c})
                else:
                    compacted_out.append(m)
            out = compacted_out
            if chars_saved > 0 and after > 0:
                after = max(1, after - (chars_saved // 4))
    elif (
        use_mode == "agent"
        and before >= 2500
        and after >= int(before * 0.98)
        and not _headroom_offline()
    ):
        crush = compress(
            messages,
            model=mid,
            model_limit=limit,
            mode="chat",
            protect_recent=protect,
        )
        c_before = int(getattr(crush, "tokens_before", 0) or 0)
        c_after = int(getattr(crush, "tokens_after", 0) or 0)
        if c_after < after:
            out = list(crush.messages or out)
            before = c_before or before
            after = c_after
    return out, before, after


def compress_lc_messages(
    messages: list[Any],
    *,
    model: str = "",
    model_limit: int | None = None,
    protect_recent: int = 4,
) -> tuple[list[Any], int, int]:
    openai_msgs = convert_to_openai_messages(messages)
    comp_oa, before, after = compress_openai_messages(
        openai_msgs,
        model=model,
        model_limit=model_limit,
        protect_recent=protect_recent,
    )
    lc_msgs = convert_to_messages(comp_oa)
    cleaned: list[Any] = []
    for m in lc_msgs:
        if isinstance(m, AIMessage) and getattr(m, "name", None):
            m = m.model_copy(update={"name": None})
        cleaned.append(m)
    return cleaned, before, after


class HeadroomCompressMiddleware(AgentMiddleware):
    """Compress growing ReAct tool history before each model call (in-process headroom)."""

    tools = ()

    def __init__(
        self,
        *,
        model_name: str = "",
        model_limit: int | None = None,
        protect_recent: int = 4,
        enabled: bool | None = None,
        min_messages: int = 4,
    ) -> None:
        self.model_name = model_name
        self.model_limit = model_limit if model_limit is not None else headroom_model_limit()
        self.protect_recent = protect_recent
        self.enabled = headroom_enabled() if enabled is None else enabled
        self.min_messages = max(2, int(min_messages))
        if self.enabled:
            _ensure_offline()

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        msgs = list(request.messages or [])
        if len(msgs) >= self.min_messages:
            try:
                msgs = gc_turn_messages(msgs, protect_recent=self.protect_recent)
            except Exception as exc:  # noqa: BLE001
                log.warning("[gc-turn] skipped: %s", exc)
        if not self.enabled or len(msgs) < self.min_messages:
            if msgs is not request.messages:
                return handler(request.override(messages=msgs))
            return handler(request)
        try:
            compressed, before, after = compress_lc_messages(
                msgs,
                model=self.model_name,
                model_limit=self.model_limit,
                protect_recent=self.protect_recent,
            )
            _log_compress(before, after, model=self.model_name)
            request = request.override(messages=compressed)
            # Prefer larger generation room after compression shrinks input.
            try:
                room = compute_dynamic_output_limit(
                    8192,
                    input_tokens=after or before,
                    context_limit=self.model_limit,
                )
                log.debug("[headroom] dynamic room=%s after=%s", room, after)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            log.warning("[headroom] compress skipped: %s", exc)
            if msgs is not request.messages:
                request = request.override(messages=msgs)
        return handler(request)

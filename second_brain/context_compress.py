from __future__ import annotations

import logging
import os
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, convert_to_messages, convert_to_openai_messages

log = logging.getLogger(__name__)


def headroom_enabled() -> bool:
    from . import config

    return config.headroom_enabled_default()


def headroom_model_limit() -> int:
    from . import config

    return config.headroom_model_limit_default()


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
        if not self.enabled or len(request.messages or []) < self.min_messages:
            return handler(request)
        try:
            compressed, before, after = compress_lc_messages(
                list(request.messages),
                model=self.model_name,
                model_limit=self.model_limit,
                protect_recent=self.protect_recent,
            )
            _log_compress(before, after, model=self.model_name)
            if compressed is not request.messages:
                request = request.override(messages=compressed)
        except Exception as exc:  # noqa: BLE001
            log.warning("[headroom] compress skipped: %s", exc)
        return handler(request)

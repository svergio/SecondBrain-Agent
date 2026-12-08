from __future__ import annotations

import logging
import os
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import convert_to_messages, convert_to_openai_messages

log = logging.getLogger(__name__)


def headroom_enabled() -> bool:
    raw = (os.environ.get("SECOND_BRAIN_HEADROOM", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def headroom_model_limit() -> int:
    raw = (os.environ.get("SECOND_BRAIN_HEADROOM_MODEL_LIMIT", "200000") or "200000").strip()
    try:
        return max(8_000, int(raw))
    except ValueError:
        return 200_000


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
    raw = (os.environ.get("SECOND_BRAIN_HEADROOM_MODE", "agent") or "agent").strip().lower()
    return raw if raw in {"agent", "chat"} else "agent"


def compress_openai_messages(
    messages: list[dict[str, Any]],
    *,
    model: str = "qwen4-35b-iq2",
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
    # mode=agent is lossless densify; fat logs/JSON often do not shrink. Fall back to chat crush.
    # Skip double compress when offline: second pass re-triggers Kompress/ModernBERT download attempts.
    if (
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
    model: str = "qwen4-35b-iq2",
    model_limit: int | None = None,
    protect_recent: int = 4,
) -> tuple[list[Any], int, int]:
    openai_msgs = convert_to_openai_messages(messages)
    compressed, before, after = compress_openai_messages(
        openai_msgs,
        model=model,
        model_limit=model_limit,
        protect_recent=protect_recent,
    )
    return convert_to_messages(compressed), before, after


class HeadroomCompressMiddleware(AgentMiddleware):
    """Compress growing ReAct tool history before each model call (in-process headroom)."""

    tools = ()

    def __init__(
        self,
        *,
        model_name: str = "qwen4-35b-iq2",
        model_limit: int | None = None,
        protect_recent: int = 4,
        enabled: bool | None = None,
        min_messages: int = 6,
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

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage, convert_to_messages, convert_to_openai_messages

log = logging.getLogger(__name__)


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
    max_output_cap: int | None = None,
) -> int:
    """OpenCode-style room = floor(context * (1 - headroom)) - input, then clamp."""
    from . import config

    cap = int(max_output_cap if max_output_cap is not None else config.token_budget_max_output())
    ctx = int(context_limit if context_limit is not None else headroom_model_limit())
    req = max(1, int(requested_max_tokens or 0))
    room = int(ctx * (1.0 - float(headroom_ratio))) - int(float(input_tokens) * 1.10)
    desired = max(req, int(min_output_tokens))
    return max(int(min_output_tokens), min(desired, max(1, room), cap))


def _content_hash(content: Any) -> str:
    raw = content if isinstance(content, str) else str(content or "")
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _drop_from_head(messages: list[Any], *, protect_recent: int, drop_n: int) -> list[Any]:
    """Remove oldest messages; never rewrite remaining bodies (KV-prefix safe)."""
    if drop_n <= 0 or not messages:
        return messages
    protect = max(1, int(protect_recent))
    max_drop = max(0, len(messages) - protect)
    n = min(int(drop_n), max_drop)
    if n <= 0:
        return messages
    log.info("[gc-turn] drop-from-head dropped=%s keep=%s", n, len(messages) - n)
    return messages[n:]


def gc_turn_messages(messages: list[Any], *, protect_recent: int = 4) -> list[Any]:
    """In-turn GC: compact duplicate/TOOL_ERROR ToolMessage bodies — never delete by index.

    Deleting ToolMessages orphans AIMessage.tool_calls and breaks the next model call.
    Keep tool_call_id; rewrite only old (outside protect_recent) duplicate/error bodies.
    """
    if not messages:
        return messages
    protect = max(1, int(protect_recent))
    cutoff = max(0, len(messages) - protect)
    seen_tool: set[str] = set()
    compact_idx: dict[int, str] = {}

    # Forward scan keeps the first copy: rewriting an early message would invalidate the
    # provider's KV prefix cache for everything after it.
    for idx in range(len(messages)):
        m = messages[idx]
        if not isinstance(m, ToolMessage):
            continue
        content = m.content if isinstance(m.content, str) else str(m.content or "")
        if content in {"[gc: duplicate tool output omitted]", "[gc: tool error compacted]"}:
            key = f"{getattr(m, 'name', '') or ''}:{_content_hash(content)}"
            seen_tool.add(key)
            continue
        key = f"{getattr(m, 'name', '') or ''}:{_content_hash(m.content)}"
        if key in seen_tool:
            if idx < cutoff:
                compact_idx[idx] = "[gc: duplicate tool output omitted]"
        else:
            seen_tool.add(key)

    for idx, m in enumerate(messages):
        if idx >= cutoff or idx in compact_idx:
            continue
        if not isinstance(m, ToolMessage):
            continue
        content = m.content if isinstance(m.content, str) else str(m.content or "")
        if content.startswith("TOOL_ERROR"):
            compact_idx[idx] = "[gc: tool error compacted]"

    if not compact_idx:
        return messages
    out: list[Any] = []
    for i, m in enumerate(messages):
        stub = compact_idx.get(i)
        if stub is not None and isinstance(m, ToolMessage):
            out.append(m.model_copy(update={"content": stub}))
        else:
            out.append(m)
    log.info("[gc-turn] compact-msgs compacted=%s keep=%s", len(compact_idx), len(out))
    return out


def _openai_is_tool(m: Any) -> bool:
    return isinstance(m, dict) and m.get("role") == "tool"


def _openai_is_assistant_tools(m: Any) -> bool:
    return isinstance(m, dict) and m.get("role") == "assistant" and bool(m.get("tool_calls"))


def _align_openai_turn_boundary(messages: list[dict[str, Any]], idx: int) -> int:
    """Advance idx so a cut never lands mid assistant(tool_calls)+tool group."""
    n = len(messages)
    if idx <= 0:
        return 0
    if idx >= n:
        return n
    i = idx
    if _openai_is_tool(messages[i]):
        while i < n and _openai_is_tool(messages[i]):
            i += 1
        return i
    if _openai_is_assistant_tools(messages[i]):
        i += 1
        while i < n and _openai_is_tool(messages[i]):
            i += 1
        return i
    return idx


def _first_openai_turn_group_size(messages: list[dict[str, Any]], *, max_n: int | None = None) -> int:
    """Size of the oldest atomic drop group (assistant+tools or lone message)."""
    if not messages:
        return 0
    limit = len(messages) if max_n is None else max(0, min(int(max_n), len(messages)))
    if limit <= 0:
        return 0
    if _openai_is_assistant_tools(messages[0]):
        n = 1
        while n < limit and _openai_is_tool(messages[n]):
            n += 1
        return n
    if _openai_is_tool(messages[0]):
        n = 1
        while n < limit and _openai_is_tool(messages[n]):
            n += 1
        return n
    return 1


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


CONTEXT_SUMMARY_MARKER = "[Context summary]"
_SUMMARIZE_SYSTEM = (
    "You compress agent conversation history for a later model turn. "
    "Output a dense bullet summary in the same language as the transcript. "
    "Keep: goals, decisions, tool findings, file/note paths, errors, open TODOs. "
    "Drop: raw dumps, repeated searches, boilerplate. "
    "If the transcript starts with an earlier [Context summary], fold it into the new summary. "
    "No preamble. Max ~40 bullets."
)


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    chars = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            chars += sum(len(str(x)) for x in c)
        tcs = m.get("tool_calls")
        if tcs:
            chars += len(str(tcs))
    return max(1, chars // 4)


def _format_openai_msg_for_summary(m: dict[str, Any], *, max_chars: int = 1200) -> str:
    role = str(m.get("role") or "?")
    content = m.get("content")
    if not isinstance(content, str):
        content = str(content or "")
    content = content.strip()
    if len(content) > max_chars:
        content = content[: max_chars // 2] + "\n...\n" + content[-(max_chars // 2) :]
    bits = [f"{role.upper()}: {content}" if content else f"{role.upper()}:"]
    tcs = m.get("tool_calls")
    if tcs:
        names = []
        for tc in tcs if isinstance(tcs, list) else []:
            if isinstance(tc, dict):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                names.append(str(tc.get("name") or fn.get("name") or "tool"))
        if names:
            bits.append("tools=" + ",".join(names[:8]))
    return " | ".join(bits)


def _truncate_msg_content(m: dict[str, Any], max_chars: int) -> dict[str, Any]:
    c = m.get("content")
    if not isinstance(c, str) or len(c) <= max_chars:
        return m
    half = max(200, max_chars // 2)
    out = dict(m)
    out["content"] = c[:half] + f"\n...[{len(c) - 2 * half} chars trimmed by context compaction]...\n" + c[-half:]
    return out


def summarize_openai_prefix(
    messages: list[dict[str, Any]],
    *,
    protect_recent: int | None = None,
    model_limit: int | None = None,
    summarize_model: str = "",
    force: bool = False,
    trigger_tokens: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Replace old turns with one summary message when context pressure is high.

    OpenCode-style emergency summarization for overnight multi-step runs.
    Intentionally busts KV prefix once — cheaper than context overflow death.
    """
    from . import config

    if not messages:
        return messages, False
    if not force and not config.context_summarize_enabled_default():
        return messages, False

    limit = int(model_limit if model_limit is not None else headroom_model_limit())
    trigger = config.context_summarize_trigger_tokens(limit)
    if trigger_tokens > 0:
        trigger = min(trigger, int(trigger_tokens))
    protect = max(
        2,
        int(
            protect_recent
            if protect_recent is not None
            else config.context_summarize_protect_default()
        ),
    )
    tokens = _estimate_tokens(messages)
    if not force and tokens < trigger:
        return messages, False
    if len(messages) <= protect + 1:
        return messages, False

    max_tok = config.context_summarize_max_tokens_default()
    target = config.context_summarize_target_tokens()
    first = messages[0] if isinstance(messages[0], dict) else {}
    head: dict[str, Any] | None = None
    if first.get("role") == "user" and CONTEXT_SUMMARY_MARKER not in str(first.get("content") or ""):
        head = _truncate_msg_content(first, 12_000)
    body_start = 1 if head is not None else 0
    fixed_tok = max_tok + (_estimate_tokens([head]) if head is not None else 0)
    recent_budget = max(2_000, target - fixed_tok)

    cutoff = max(body_start, len(messages) - protect)
    acc = 0
    budget_cut = len(messages)
    for i in range(len(messages) - 1, body_start - 1, -1):
        acc += _estimate_tokens([messages[i]])
        if acc > recent_budget and len(messages) - i > 2:
            break
        budget_cut = i
    cutoff = max(cutoff, budget_cut)
    cutoff = _align_openai_turn_boundary(messages, cutoff)
    if cutoff >= len(messages):
        cutoff = _align_openai_turn_boundary(messages, max(body_start, len(messages) - 2))
    if cutoff >= len(messages) or cutoff <= body_start:
        return messages, False
    old = messages[body_start:cutoff]
    recent = messages[cutoff:]
    if len(old) < 2:
        return messages, False
    per_msg_chars = max(400, (recent_budget * 4) // max(1, len(recent)))
    recent = [_truncate_msg_content(m, per_msg_chars) if isinstance(m, dict) else m for m in recent]

    # Spread the summarizer input budget over ALL old turns so late turns are not dropped.
    lines: list[str] = []
    budget = 60_000
    msg_cap = max(300, min(1500, budget // max(1, len(old))))
    for m in old:
        if not isinstance(m, dict):
            continue
        is_prev_summary = CONTEXT_SUMMARY_MARKER in str(m.get("content") or "")
        lines.append(_format_openai_msg_for_summary(m, max_chars=6000 if is_prev_summary else msg_cap))
    transcript = "\n".join(lines).strip()
    if len(transcript) < 400:
        return messages, False

    mid = (summarize_model or config.decision_model() or config.default_model() or "").strip()
    if not mid:
        return messages, False

    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        from .llm import extract_message_text, make_chat_openai

        llm = make_chat_openai(
            mid,
            thinking=False,
            temperature=0.1,
            max_tokens=max_tok,
            # ~17k-token transcript at ~110 tok/s prefill plus 1.5k output at ~14 tok/s exceeds 180s.
            timeout=min(600, config.provider_timeout_sec()),
            max_retries=0,
        )
        resp = llm.invoke(
            [
                SystemMessage(content=_SUMMARIZE_SYSTEM),
                HumanMessage(
                    content=(
                        f"Transcript ({len(old)} messages, ~{tokens} est. tokens, "
                        f"limit={limit}):\n\n{transcript}"
                    )
                ),
            ]
        )
        summary = (extract_message_text(resp, model=mid, phase="context-summarize", record_usage=True) or "").strip()
    except Exception as exc:  # noqa: BLE001
        log.warning("[context-summarize] failed: %s", exc)
        return messages, False

    if len(summary) < 40:
        log.warning("[context-summarize] empty/short summary — keep original")
        return messages, False

    body = (
        f"{CONTEXT_SUMMARY_MARKER}\n"
        f"Compressed {len(old)} earlier messages (~{tokens} tok est.) for context room.\n\n"
        f"{summary}"
    )
    out = [*([head] if head is not None else []), {"role": "user", "content": body}, *recent]
    log.info(
        "[context-summarize] old=%s recent=%s est_tok=%s -> after_tok=%s summary_chars=%s model=%s",
        len(old),
        len(recent),
        tokens,
        _estimate_tokens(out),
        len(summary),
        mid,
    )
    try:
        from .mainw_forensics import log_event

        log_event(
            "context_summarize",
            old=len(old),
            recent=len(recent),
            tokens_est=tokens,
            summary_chars=len(summary),
            model=mid,
        )
    except Exception:  # noqa: BLE001
        pass
    return out, True


def compress_openai_messages(
    messages: list[dict[str, Any]],
    *,
    model: str = "",
    model_limit: int | None = None,
    protect_recent: int = 4,
    mode: str | None = None,
    summarize_trigger_tokens: int = 0,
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
    char_budget = int(limit * 4 * 0.45)

    if has_tool_history and saved_pct < 5.0 and before_chars > char_budget:
        # KV-safe: drop oldest atomic turn groups (never orphan ToolMessages).
        target = max(char_budget, 1)
        dropped = 0
        # The root task message carries the answer format; dropping it also busts the KV prefix.
        root = out[:1] if out and isinstance(out[0], dict) and out[0].get("role") == "user" else []
        rest = out[len(root):]
        while len(rest) > protect:
            chars = sum(len(str(m.get("content") or "")) for m in root + rest if isinstance(m, dict))
            if chars <= target:
                break
            max_drop = len(rest) - protect
            drop_n = _first_openai_turn_group_size(rest, max_n=max_drop)
            if drop_n <= 0:
                break
            rest = rest[drop_n:]
            dropped += drop_n
        out = root + rest
        if dropped:
            log.info("[headroom] drop-from-head dropped=%s keep=%s", dropped, len(out))
            after = max(1, after - max(1, (before_chars - target) // 4)) if after > 0 else after
    elif (
        not has_tool_history
        and use_mode == "agent"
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

    # OpenCode-style LLM summary when still above pressure threshold (overnight saver).
    pressure_tok = after if after > 0 else _estimate_tokens(out)
    try:
        from . import config as _cfg

        trigger = _cfg.context_summarize_trigger_tokens(limit)
        sum_protect = max(protect, _cfg.context_summarize_protect_default())
    except Exception:  # noqa: BLE001
        trigger = int(limit * 0.80)
        sum_protect = max(protect, 6)
    if summarize_trigger_tokens > 0:
        trigger = min(trigger, int(summarize_trigger_tokens))
    if pressure_tok >= trigger:
        summarized, did = summarize_openai_prefix(
            out,
            protect_recent=sum_protect,
            model_limit=limit,
            summarize_model=model,
            trigger_tokens=summarize_trigger_tokens,
        )
        if did:
            out = summarized
            after = _estimate_tokens(out)
            log.info("[context-summarize] post-compress est_tok=%s", after)
    return out, before, after


def compress_lc_messages(
    messages: list[Any],
    *,
    model: str = "",
    model_limit: int | None = None,
    protect_recent: int = 4,
    summarize_trigger_tokens: int = 0,
) -> tuple[list[Any], int, int]:
    openai_msgs = convert_to_openai_messages(messages)
    comp_oa, before, after = compress_openai_messages(
        openai_msgs,
        model=model,
        model_limit=model_limit,
        protect_recent=protect_recent,
        summarize_trigger_tokens=summarize_trigger_tokens,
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
        summarize_trigger_tokens: int = 0,
    ) -> None:
        self.model_name = model_name
        self.summarize_trigger_tokens = max(0, int(summarize_trigger_tokens))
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
        from .chat_slots import available_context_tokens, update_current_slot

        msgs = list(request.messages or [])
        if len(msgs) >= self.min_messages:
            try:
                msgs = gc_turn_messages(msgs, protect_recent=self.protect_recent)
            except Exception as exc:  # noqa: BLE001
                log.warning("[gc-turn] skipped: %s", exc)
        req_max = int((request.model_settings or {}).get("max_tokens") or 8192)
        msg_chars = sum(len(str(getattr(m, "content", "") or "")) for m in msgs)
        update_current_slot(input_chars=msg_chars, max_tokens=req_max)
        eff_limit = min(self.model_limit, available_context_tokens(self.model_limit))
        try:
            from .long_read import fold_tool_messages

            msgs = fold_tool_messages(msgs, model_limit=eff_limit, protect_recent=self.protect_recent)
        except Exception as exc:  # noqa: BLE001
            log.warning("[fold] skipped: %s", exc)
        if not self.enabled or len(msgs) < self.min_messages:
            if msgs is not request.messages:
                return handler(request.override(messages=msgs))
            return handler(request)
        try:
            compressed, before, after = compress_lc_messages(
                msgs,
                model=self.model_name,
                model_limit=eff_limit,
                protect_recent=self.protect_recent,
                summarize_trigger_tokens=self.summarize_trigger_tokens,
            )
            _log_compress(before, after, model=self.model_name)
            comp_chars = sum(len(str(getattr(m, "content", "") or "")) for m in compressed)
            update_current_slot(input_chars=comp_chars, max_tokens=req_max)
            eff_limit = min(self.model_limit, available_context_tokens(self.model_limit))
            request = request.override(messages=compressed)
            # Prefer larger generation room after compression shrinks input.
            try:
                room = compute_dynamic_output_limit(
                    8192,
                    input_tokens=after or before,
                    context_limit=eff_limit,
                )
                log.debug("[headroom] dynamic room=%s after=%s", room, after)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            log.warning("[headroom] compress skipped: %s", exc)
            if msgs is not request.messages:
                request = request.override(messages=msgs)
        return handler(request)

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Callable

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from . import config
from .agent_session import (
    append_session_turn,
    default_session_id,
    history_enabled,
    load_session_messages,
)
from .context_compress import (
    HeadroomCompressMiddleware,
    compute_dynamic_output_limit,
    headroom_enabled,
    headroom_model_limit,
)
from .llm import extract_reasoning_text, finish_reason_of, make_chat_openai
from .skills import skills_catalog_block
from .thinking import SequentialThinkingSession
from .tools import build_tools, http_json, obsidian_request
from .vault_grounding import prepend_grounding

log = logging.getLogger(__name__)

TOOL_BUDGET_LANDING_MSG = (
    "CRITICAL - MAXIMUM STEPS REACHED\n"
    "The maximum number of steps allowed for this task has been reached. "
    "Tools are disabled until next user input. Respond with text only.\n"
    "STRICT REQUIREMENTS:\n"
    "1. Do NOT make any tool calls\n"
    "2. MUST provide a text response summarizing work done so far\n"
    "3. List any remaining tasks that were not completed\n"
)

DOOM_LOOP_LANDING_MSG = (
    "CRITICAL - DOOM LOOP DETECTED\n"
    "The same tool was called with identical arguments 3 times. "
    "Tools are disabled. Respond with text only summarizing gathered results "
    "and what remains unfinished. Do NOT retry the same tool call."
)

CONTINUE_AFTER_OUTPUT_LIMIT = (
    "Your last response hit the output token limit (finish_reason: length). "
    "Do NOT apologize, recap, or repeat any headings or text already written. "
    "Continue writing from the exact character/sentence where you stopped until the document is complete."
)

THINKING_AGENTS = frozenset(
    {
        "hybrid-planner",
        "curate-decide",
        "curate-stage",
        "inkling-delegate",
        "inkling-vault-hands",
        "wiki-extract",
        "wiki-search",
    }
)


def _canonical_tool_args(args: Any) -> str:
    try:
        raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        raw = str(args)
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


class ToolBudgetMiddleware(AgentMiddleware):
    """Soft-land after max tool steps or doom-loop; keep tool schemas for KV-cache."""

    tools = ()

    def __init__(self, *, max_tool_steps: int, counter: dict[str, int]) -> None:
        self.max_tool_steps = max(0, int(max_tool_steps))
        self.counter = counter
        self._call_sigs: list[str] = []

    def note_tool_call(self, name: str, args: Any = None) -> bool:
        """Record a tool call; return True if doom-loop tripped (3 identical)."""
        sig = f"{name}:{_canonical_tool_args(args)}"
        self._call_sigs.append(sig)
        if len(self._call_sigs) >= 3 and self._call_sigs[-1] == self._call_sigs[-2] == self._call_sigs[-3]:
            self.counter["doom_loop"] = 1
            return True
        # alternating A-B-A-B with identical pairs
        if (
            len(self._call_sigs) >= 4
            and self._call_sigs[-1] == self._call_sigs[-3]
            and self._call_sigs[-2] == self._call_sigs[-4]
            and self._call_sigs[-1] != self._call_sigs[-2]
        ):
            self.counter["doom_loop"] = 1
            return True
        return False

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        raw_msgs = list(request.messages or [])
        msgs: list[Any] = []
        sanitized = False
        for m in raw_msgs:
            if isinstance(m, AIMessage) and getattr(m, "name", None):
                m = m.model_copy(update={"name": None})
                sanitized = True
            msgs.append(m)
        if sanitized:
            request = request.override(messages=msgs)

        # Rebuild signatures from recent AI tool-call messages (idempotent per wrap)
        sigs: list[str] = []
        for m in msgs:
            if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
                for call in m.tool_calls or []:
                    sigs.append(f"{call.get('name') or ''}:{_canonical_tool_args(call.get('args'))}")
        self._call_sigs = sigs
        doom = False
        if len(sigs) >= 3 and sigs[-1] == sigs[-2] == sigs[-3]:
            doom = True
        elif (
            len(sigs) >= 4
            and sigs[-1] == sigs[-3]
            and sigs[-2] == sigs[-4]
            and sigs[-1] != sigs[-2]
        ):
            doom = True
        if doom:
            self.counter["doom_loop"] = 1

        n = int(self.counter.get("n") or 0)
        doom = bool(self.counter.get("doom_loop"))
        if n < self.max_tool_steps and not doom:
            return handler(request)

        landing = DOOM_LOOP_LANDING_MSG if doom else TOOL_BUDGET_LANDING_MSG
        if not (
            msgs
            and isinstance(msgs[-1], HumanMessage)
            and (TOOL_BUDGET_LANDING_MSG in str(getattr(msgs[-1], "content", "") or "")
                 or DOOM_LOOP_LANDING_MSG in str(getattr(msgs[-1], "content", "") or ""))
        ):
            msgs = msgs + [HumanMessage(content=landing)]

        # Keep tool schemas so provider KV-cache for system+tools prefix stays warm.
        return handler(request.override(messages=msgs, tool_choice="none"))


def _default_system() -> str:
    base = config.load_prompt(
        "default.md",
        """\
Ты агент внутри Библиотеки (Obsidian vault). Prefer vault_rag → obsidian_get/_HOME → vault_grep.
REST = локальные руки. Никогда не пиши в Важно/. Будь кратким.
""",
    )
    catalog = skills_catalog_block()
    if catalog:
        return base.rstrip() + "\n\n" + catalog
    return base


DEFAULT_SYSTEM = _default_system()


def _extract_answer(messages: list[Any]) -> str:
    from .llm import extract_message_text

    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            text = extract_message_text(msg, record_usage=False)
            if text:
                return text
            content = msg.content
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(str(block.get("text") or ""))
                    elif isinstance(block, str):
                        parts.append(block)
                text = "".join(parts).strip()
                if text:
                    return text
    return ""


def _ai_text_preview(msg: AIMessage) -> str:
    from .llm import extract_message_text

    return (extract_message_text(msg, record_usage=False) or "")[:400]


def _build_trace(messages: list[Any]) -> list[dict[str, Any]]:
    trace: list[dict[str, Any]] = []
    step = 0
    pending_calls: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if isinstance(msg, AIMessage):
            reasoning = extract_reasoning_text(msg)
            text_preview = _ai_text_preview(msg)
            if getattr(msg, "tool_calls", None):
                for call in msg.tool_calls or []:
                    step += 1
                    call_id = str(call.get("id") or call.get("name") or step)
                    entry = {
                        "step": step,
                        "tool": call.get("name"),
                        "args": json.dumps(call.get("args") or {}, ensure_ascii=False)[:500],
                        "result": "",
                        "reasoning": reasoning[:800] if reasoning else "",
                        "text": text_preview,
                    }
                    pending_calls[call_id] = entry
                    trace.append(entry)
            elif reasoning or text_preview:
                step += 1
                trace.append(
                    {
                        "step": step,
                        "tool": None,
                        "args": "",
                        "result": "",
                        "reasoning": reasoning[:800] if reasoning else "",
                        "text": text_preview,
                    }
                )
        elif isinstance(msg, ToolMessage):
            call_id = str(getattr(msg, "tool_call_id", "") or "")
            entry = pending_calls.get(call_id)
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            if entry is not None:
                entry["result"] = content[:1500]
            else:
                step += 1
                trace.append(
                    {
                        "step": step,
                        "tool": getattr(msg, "name", "tool"),
                        "args": "",
                        "result": content[:1500],
                        "reasoning": "",
                        "text": "",
                    }
                )
    return trace


def _should_enable_delegate(model: str, enable_delegate: bool | None) -> bool:
    if enable_delegate is False:
        return False
    if enable_delegate is True:
        return True
    chosen = (model or "").strip().casefold()
    decision = (config.decision_model() or "").strip().casefold()
    return bool(chosen and decision and chosen == decision)


def _resolve_thinking(agent_name: str, thinking: bool | None) -> bool:
    if thinking is not None:
        return bool(thinking)
    raw = (config.env("SECOND_BRAIN_AGENT_THINKING", "") or "").strip().lower()
    if raw in {"0", "false", "off", "no"}:
        return False
    if raw in {"1", "true", "on", "yes"}:
        return True
    return (agent_name or "").strip() in THINKING_AGENTS or True


def _continue_truncated_answer(
    *,
    llm: Any,
    messages: list[Any],
    max_continuations: int = 2,
) -> tuple[str, list[Any]]:
    """Stitch auto-continuations when the last AIMessage hit finish_reason=length."""
    answer = _extract_answer(messages)
    if not answer:
        return answer, messages
    last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    if last_ai is None:
        return answer, messages
    reason = finish_reason_of(last_ai)
    if reason not in {"length", "max_tokens", "max_length"}:
        return answer, messages

    chunks = [answer]
    working = list(messages)
    for i in range(max_continuations):
        log.info("[harness] output-limit continuation %s/%s", i + 1, max_continuations)
        cont_msgs = working + [HumanMessage(content=CONTINUE_AFTER_OUTPUT_LIMIT)]
        try:
            resp = llm.invoke(cont_msgs)
        except Exception as exc:  # noqa: BLE001
            log.warning("[harness] continuation failed: %s", exc)
            break
        from .llm import extract_message_text

        piece = extract_message_text(resp, record_usage=True)
        if not piece:
            break
        chunks.append(piece)
        working = cont_msgs + [resp]
        if finish_reason_of(resp) not in {"length", "max_tokens", "max_length"}:
            break
    return "".join(chunks), working


def run_agent_loop(
    task: str,
    model: str = "",
    max_steps: int = 12,
    max_tokens: int = 1200,
    system_prompt: str | None = None,
    on_step: Callable[[dict[str, Any]], None] | None = None,
    agent_name: str = "second-brain-agent",
    include_tools: set[str] | None = None,
    extra_tools: list[Any] | None = None,
    base_url: str = "",
    api_key: str = "",
    session_id: str = "",
    enable_history: bool | None = None,
    enable_grounding: bool = True,
    enable_delegate: bool | None = None,
    broker: Any | None = None,
    run_id: str = "",
    thinking: bool | None = None,
    max_continuations: int = 2,
) -> dict[str, Any]:
    thinking_session = SequentialThinkingSession()
    tool_step: dict[str, int] = {"n": 0, "doom_loop": 0}
    chosen = (model or config.default_model()).strip()
    use_history = history_enabled() if enable_history is None else bool(enable_history)
    sid = (session_id or "").strip() or (default_session_id(agent_name, run_id) if use_history else "")
    want_delegate = _should_enable_delegate(chosen, enable_delegate) and broker is not None
    use_thinking = _resolve_thinking(agent_name, thinking)
    budget_mw = ToolBudgetMiddleware(max_tool_steps=max_steps, counter=tool_step)

    def on_tool(name: str) -> None:
        tool_step["n"] += 1
        if on_step:
            on_step({"step": tool_step["n"], "max_steps": max_steps, "phase": "tool", "tool": name})

    if on_step:
        on_step({"step": 0, "max_steps": max_steps, "phase": "llm"})

    resolved_system = (system_prompt or _default_system()).rstrip()
    if "Available agent skills" not in resolved_system:
        catalog = skills_catalog_block()
        if catalog:
            resolved_system = resolved_system + "\n\n" + catalog
    if want_delegate and "delegate_to_inkling" not in resolved_system:
        resolved_system += (
            "\n\nHeavy search/scrape/tool tours go through `delegate_to_inkling`; "
            "you write and decide from notes. "
            + config.note_language_instruction()
        )
    if "independent tool calls in parallel" not in resolved_system.lower():
        resolved_system += (
            "\n\n# Harness\n"
            "- Run independent tool calls in parallel when they do not depend on each other.\n"
            "- Use todowrite/todoread for multi-step plans; mark items in_progress and completed.\n"
            "- Prefer duckdb_query for tabular math and jupyter_exec for Python calculations.\n"
        )

    # Rough input estimate for dynamic room (refined after headroom if present)
    est_input = max(500, (len(resolved_system) + len(task)) // 4)
    dyn_max = compute_dynamic_output_limit(
        max_tokens,
        input_tokens=est_input,
        context_limit=headroom_model_limit(),
    )

    provider_timeout = float(config.provider_timeout_sec())
    if (base_url or "").strip():
        from .llm import make_planner_chat_openai

        try:
            planner_timeout = float(config.env("HYBRID_PLANNER_TIMEOUT_SEC", "") or provider_timeout)
        except ValueError:
            planner_timeout = provider_timeout
        llm = make_planner_chat_openai(
            chosen,
            base_url=base_url.strip(),
            api_key=api_key,
            thinking=use_thinking,
            temperature=0.2,
            max_tokens=dyn_max,
            timeout=planner_timeout,
            max_retries=1,
        )
    else:
        llm = make_chat_openai(
            chosen,
            thinking=use_thinking,
            temperature=0.2,
            max_tokens=dyn_max,
            timeout=provider_timeout,
            max_retries=1,
        )

    tools = build_tools(
        thinking_session,
        on_tool=on_tool,
        include=include_tools,
        extra_tools=extra_tools,
        broker=broker,
        enable_delegate=want_delegate,
        parent_model=chosen,
        session_id=sid or "global-tandem",
    )

    middleware: list[Any] = []
    if headroom_enabled():
        middleware.append(
            HeadroomCompressMiddleware(
                model_name=chosen or config.decision_model(),
                protect_recent=4,
            )
        )
    middleware.append(budget_mw)

    agent = create_agent(
        model=llm,
        tools=tools,
        system_prompt=resolved_system,
        middleware=middleware,
    )

    grounded_task = prepend_grounding(task, enabled=enable_grounding)
    prior: list[Any] = []
    if use_history and sid:
        prior = load_session_messages(sid)
    invoke_messages: list[Any] = list(prior) + [HumanMessage(content=grounded_task)]

    try:
        result = agent.invoke(
            {"messages": invoke_messages},
            config={"recursion_limit": max(64, max_steps * 12)},
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"langgraph error: {exc}",
            "mode": "langgraph",
            "thoughtHistoryLength": len(thinking_session.thought_history),
            "trace": [],
            "session_id": sid or None,
        }

    messages = list(result.get("messages") or [])
    trace = _build_trace(messages)
    for entry in trace:
        if entry.get("reasoning") or entry.get("tool"):
            log.info(
                "[agent-step] agent=%s step=%s thought=%s tools=%s",
                agent_name,
                entry.get("step"),
                (entry.get("reasoning") or entry.get("text") or "")[:160],
                entry.get("tool") or "-",
            )

    answer, messages = _continue_truncated_answer(
        llm=llm,
        messages=messages,
        max_continuations=max(0, int(max_continuations)),
    )

    if use_history and sid:
        new_tail = messages[len(prior) :] if prior else messages
        try:
            append_session_turn(
                sid,
                new_tail,
                meta={
                    "agent_name": agent_name,
                    "model": chosen,
                    "run_id": run_id,
                    "thinking": use_thinking,
                },
            )
        except Exception:  # noqa: BLE001
            pass

    return {
        "ok": True,
        "answer": answer or _extract_answer(messages),
        "steps": max(tool_step["n"], len(trace)),
        "trace": trace,
        "mode": "langgraph",
        "thoughtHistoryLength": len(thinking_session.thought_history),
        "model": chosen,
        "session_id": sid or None,
        "max_tokens": dyn_max,
        "doom_loop": bool(tool_step.get("doom_loop")),
    }


def health_status() -> dict[str, Any]:
    omlx = config.api_base_meta()
    status: dict[str, Any] = {
        "api_base": omlx["active"],
        "api_base_source": omlx.get("source"),
        "api_base_primary": omlx.get("primary"),
        "api_base_fallback": omlx.get("fallback") or None,
        "model_default": config.default_model(),
        "searxng": config.searx_url(),
        "obsidian_base": config.obsidian_base(),
        "vault": str(config.vault_root()),
        "runtime": "langgraph-create_agent",
        "headroom": headroom_enabled(),
        "agent_history": history_enabled(),
    }
    try:
        models = http_json(f"{omlx['active']}/models", timeout=10)
        status["omlx"] = "ok"
        status["models"] = [m.get("id") for m in models.get("data", [])]
    except Exception as exc:  # noqa: BLE001
        status["omlx"] = f"error: {exc}"
    try:
        from .tools import searx_healthcheck

        ok, reason = searx_healthcheck(timeout=8.0)
        status["searxng_status"] = reason if ok else f"DOWN: {reason}"
        status["searxng_ok"] = ok
    except Exception as exc:  # noqa: BLE001
        status["searxng_status"] = f"DOWN: {exc}"
        status["searxng_ok"] = False
    try:
        code, body = obsidian_request("GET", "/", timeout=4)
        status["obsidian_status"] = f"ok http={code}"
        payload = json.loads(body)
        status["obsidian_authenticated"] = payload.get("authenticated")
        status["obsidian_plugin"] = (payload.get("manifest") or {}).get("version")
    except Exception as exc:  # noqa: BLE001
        status["obsidian_status"] = f"fs-fallback (REST offline: {type(exc).__name__})"
    return status

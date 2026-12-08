from __future__ import annotations

import json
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
from .context_compress import HeadroomCompressMiddleware, headroom_enabled
from .llm import make_chat_openai
from .skills import skills_catalog_block
from .thinking import SequentialThinkingSession
from .tools import build_tools, http_json, obsidian_request
from .vault_grounding import prepend_grounding

TOOL_BUDGET_LANDING_MSG = (
    "Tool call budget reached. Using the tool results gathered above, "
    "produce your final response now without calling any further tools."
)


class ToolBudgetMiddleware(AgentMiddleware):
    """Soft-land after max tool steps: keep ToolMessages, preserve tool schemas when needed, force final answer."""

    tools = ()

    def __init__(self, *, max_tool_steps: int, counter: dict[str, int]) -> None:
        self.max_tool_steps = max(0, int(max_tool_steps))
        self.counter = counter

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

        n = int(self.counter.get("n") or 0)
        if n < self.max_tool_steps:
            return handler(request)

        if not (
            msgs
            and isinstance(msgs[-1], HumanMessage)
            and TOOL_BUDGET_LANDING_MSG in str(getattr(msgs[-1], "content", "") or "")
        ):
            msgs = msgs + [HumanMessage(content=TOOL_BUDGET_LANDING_MSG)]

        has_tool_history = any(
            isinstance(m, ToolMessage)
            or (isinstance(m, AIMessage) and bool(getattr(m, "tool_calls", None)))
            for m in msgs
        )
        if has_tool_history:
            return handler(request.override(messages=msgs, tool_choice="none"))
        return handler(request.override(tools=[], messages=msgs, tool_choice="none"))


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
            text = extract_message_text(msg)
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


def _build_trace(messages: list[Any]) -> list[dict[str, Any]]:
    trace: list[dict[str, Any]] = []
    step = 0
    pending_calls: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for call in msg.tool_calls or []:
                step += 1
                call_id = str(call.get("id") or call.get("name") or step)
                entry = {
                    "step": step,
                    "tool": call.get("name"),
                    "args": json.dumps(call.get("args") or {}, ensure_ascii=False)[:500],
                    "result": "",
                }
                pending_calls[call_id] = entry
                trace.append(entry)
        elif isinstance(msg, ToolMessage):
            call_id = str(getattr(msg, "tool_call_id", "") or "")
            entry = pending_calls.get(call_id)
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            if entry is not None:
                entry["result"] = content[:1500]
            else:
                step += 1
                trace.append(
                    {"step": step, "tool": getattr(msg, "name", "tool"), "args": "", "result": content[:1500]}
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
) -> dict[str, Any]:
    thinking = SequentialThinkingSession()
    tool_step = {"n": 0}
    chosen = (model or config.default_model()).strip()
    use_history = history_enabled() if enable_history is None else bool(enable_history)
    sid = (session_id or "").strip() or (default_session_id(agent_name, run_id) if use_history else "")
    want_delegate = _should_enable_delegate(chosen, enable_delegate) and broker is not None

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

    if (base_url or "").strip():
        from .llm import make_planner_chat_openai

        try:
            planner_timeout = float(config.env("HYBRID_PLANNER_TIMEOUT_SEC", "600") or "600")
        except ValueError:
            planner_timeout = 600.0
        llm = make_planner_chat_openai(
            chosen,
            base_url=base_url.strip(),
            api_key=api_key,
            temperature=0.2,
            max_tokens=max_tokens,
            timeout=planner_timeout,
            max_retries=1,
        )
    else:
        llm = make_chat_openai(chosen, temperature=0.2, max_tokens=max_tokens)

    tools = build_tools(
        thinking,
        on_tool=on_tool,
        include=include_tools,
        extra_tools=extra_tools,
        broker=broker,
        enable_delegate=want_delegate,
        parent_model=chosen,
    )

    middleware: list[Any] = []
    if headroom_enabled():
        middleware.append(
            HeadroomCompressMiddleware(
                model_name=chosen or config.decision_model(),
                protect_recent=4,
            )
        )
    # Soft landing: after max_steps tool calls, strip tools and force a final answer
    # from already-received ToolMessages (Cursor/OpenCode style — no RecursionError).
    middleware.append(
        ToolBudgetMiddleware(max_tool_steps=max_steps, counter=tool_step)
    )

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
        # LangGraph counts model+tool nodes per hop; scale recursion limit with max_steps.
        result = agent.invoke(
            {"messages": invoke_messages},
            config={"recursion_limit": max(64, max_steps * 12)},
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"langgraph error: {exc}",
            "mode": "langgraph",
            "thoughtHistoryLength": len(thinking.thought_history),
            "trace": [],
            "session_id": sid or None,
        }

    messages = list(result.get("messages") or [])
    if use_history and sid:
        # Persist only this turn's human + trailing AI/tool messages (not full prior reload)
        new_tail = messages[len(prior) :] if prior else messages
        try:
            append_session_turn(
                sid,
                new_tail,
                meta={"agent_name": agent_name, "model": chosen, "run_id": run_id},
            )
        except Exception:  # noqa: BLE001
            pass

    return {
        "ok": True,
        "answer": _extract_answer(messages),
        "steps": max(tool_step["n"], len(_build_trace(messages))),
        "trace": _build_trace(messages),
        "mode": "langgraph",
        "thoughtHistoryLength": len(thinking.thought_history),
        "model": chosen,
        "session_id": sid or None,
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

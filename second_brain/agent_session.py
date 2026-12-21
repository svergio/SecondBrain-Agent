from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    convert_to_messages,
    convert_to_openai_messages,
)

from . import config

_SAFE_ID = re.compile(r"[^a-zA-Z0-9._-]+")


def history_enabled() -> bool:
    return config.history_enabled_default()


def history_max_chars() -> int:
    raw = (os.environ.get("SECOND_BRAIN_AGENT_HISTORY_MAX_CHARS", "80000") or "80000").strip()
    try:
        return max(4_000, int(raw))
    except ValueError:
        return 80_000


def sanitize_session_id(session_id: str) -> str:
    sid = (session_id or "").strip() or "default"
    sid = _SAFE_ID.sub("-", sid).strip("-._")
    return (sid or "default")[:120]


def sessions_dir(vault: Path | None = None) -> Path:
    root = Path(vault) if vault is not None else config.vault_root()
    return root / "Raw" / "_machine" / "agent_sessions"


def session_path(session_id: str, vault: Path | None = None) -> Path:
    return sessions_dir(vault) / f"{sanitize_session_id(session_id)}.jsonl"


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _msg_chars(msg: dict[str, Any]) -> int:
    content = msg.get("content")
    if isinstance(content, str):
        n = len(content)
    elif isinstance(content, list):
        n = sum(len(str(x)) for x in content)
    else:
        n = len(str(content or ""))
    for tc in msg.get("tool_calls") or []:
        n += len(json.dumps(tc, ensure_ascii=False))
    return n


def _inject_prior_reasoning(openai_msgs: list[dict[str, Any]], messages: list[Any]) -> list[dict[str, Any]]:
    """Attach readable [Prior reasoning] for cross-model handoff (OpenCode-style)."""
    try:
        from .llm import extract_reasoning_text
    except Exception:  # noqa: BLE001
        return openai_msgs
    out: list[dict[str, Any]] = []
    lc_idx = 0
    for m in openai_msgs:
        row = dict(m) if isinstance(m, dict) else {"role": "assistant", "content": str(m)}
        if row.get("role") == "assistant" and lc_idx < len(messages):
            while lc_idx < len(messages) and not isinstance(messages[lc_idx], AIMessage):
                lc_idx += 1
            if lc_idx < len(messages) and isinstance(messages[lc_idx], AIMessage):
                reasoning = extract_reasoning_text(messages[lc_idx])
                content = str(row.get("content") or "")
                if reasoning and "[Prior reasoning]" not in content:
                    prefix = f"[Prior reasoning]: {reasoning[:2000]}\n\n"
                    row["content"] = prefix + content
                    row["reasoning"] = reasoning[:4000]
                lc_idx += 1
        out.append(row)
    return out


def append_session_turn(
    session_id: str,
    messages: list[BaseMessage | dict[str, Any]],
    *,
    vault: Path | None = None,
    meta: dict[str, Any] | None = None,
) -> Path:
    path = session_path(session_id, vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    if messages and isinstance(messages[0], BaseMessage):
        openai_msgs = convert_to_openai_messages(messages)
        openai_msgs = _inject_prior_reasoning(openai_msgs, list(messages))
    else:
        openai_msgs = list(messages)
    row = {
        "ts": _utc(),
        "session_id": sanitize_session_id(session_id),
        "messages": openai_msgs,
        "meta": meta or {},
    }
    line = json.dumps(row, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    _archive([line], path)
    return path


def load_session_messages(
    session_id: str,
    *,
    vault: Path | None = None,
    max_chars: int | None = None,
) -> list[BaseMessage]:
    path = session_path(session_id, vault)
    if not path.is_file():
        return []
    budget = history_max_chars() if max_chars is None else max(1_000, int(max_chars))
    collected: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    # newest turns first, then reverse to chronological
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        batch = list(row.get("messages") or [])
        if not batch:
            continue
        # Prefer content that already includes [Prior reasoning] for model switches
        for m in batch:
            if isinstance(m, dict) and m.get("role") == "assistant":
                reasoning = str(m.get("reasoning") or "").strip()
                content = str(m.get("content") or "")
                if reasoning and "[Prior reasoning]" not in content:
                    m["content"] = f"[Prior reasoning]: {reasoning[:2000]}\n\n{content}"
        batch_chars = sum(_msg_chars(m) for m in batch if isinstance(m, dict))
        if collected and sum(_msg_chars(m) for m in collected) + batch_chars > budget:
            break
        collected = batch + collected
        if sum(_msg_chars(m) for m in collected) >= budget:
            break
    collected = _trim_history_to_budget(collected, budget)
    if not collected:
        return []
    try:
        return list(convert_to_messages(collected))
    except Exception:  # noqa: BLE001
        out: list[BaseMessage] = []
        for m in collected:
            role = str(m.get("role") or "")
            content = m.get("content") or ""
            if role == "user":
                out.append(HumanMessage(content=str(content)))
            elif role == "assistant":
                out.append(AIMessage(content=str(content), tool_calls=m.get("tool_calls") or []))
            elif role == "tool":
                out.append(
                    ToolMessage(
                        content=str(content),
                        tool_call_id=str(m.get("tool_call_id") or "unknown"),
                    )
                )
        return out


def _is_assistant_with_tools(msg: dict[str, Any]) -> bool:
    return str(msg.get("role") or "") == "assistant" and bool(msg.get("tool_calls"))


def _trim_history_to_budget(msgs: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """Drop from the front in turn groups; never leave orphan ToolMessages."""
    out = [m for m in msgs if isinstance(m, dict)]
    while out and sum(_msg_chars(m) for m in out) > budget:
        if _is_assistant_with_tools(out[0]):
            i = 1
            while i < len(out) and str(out[i].get("role") or "") == "tool":
                i += 1
            out = out[i:]
        else:
            out = out[1:]
    while out and str(out[0].get("role") or "") == "tool":
        out = out[1:]
    return out


def session_ttl_hours() -> int:
    raw = (os.environ.get("SECOND_BRAIN_SESSION_TTL_HOURS", "24") or "24").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 24


def _archive(lines: list[str], path: Path) -> bool:
    from .session_archive import archive_jsonl_lines

    try:
        archive_jsonl_lines(lines)
        return True
    except Exception as exc:  # noqa: BLE001
        logging.warning("session archive failed for %s, keeping JSONL: %s", path.name, exc)
        return False


def gc_agent_sessions(vault: Path | None = None, *, max_turns: int = 40) -> dict[str, Any]:
    """Archive expired/compacted turns to SQLite, then compact or delete session JSONL."""
    root = sessions_dir(vault)
    if not root.is_dir():
        return {"ok": True, "compacted": 0, "deleted": 0}
    ttl_sec = session_ttl_hours() * 3600
    now = datetime.now(timezone.utc).timestamp()
    compacted = 0
    deleted = 0
    for path in root.glob("*.jsonl"):
        try:
            age = now - path.stat().st_mtime
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if age > ttl_sec:
                if _archive(lines, path):
                    path.unlink(missing_ok=True)
                    deleted += 1
                continue
            if len(lines) <= max_turns or not _archive(lines[:-max_turns], path):
                continue
            kept = lines[-max_turns:]
            # Shrink old tool bodies in kept lines
            rewritten: list[str] = []
            for i, line in enumerate(kept):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    rewritten.append(line)
                    continue
                msgs = list(row.get("messages") or [])
                if i < max(0, len(kept) - 8):
                    for m in msgs:
                        if isinstance(m, dict) and m.get("role") == "tool":
                            c = str(m.get("content") or "")
                            if len(c) > 400:
                                m["content"] = c[:200] + "\n[GC: compacted]\n" + c[-100:]
                row["messages"] = msgs
                rewritten.append(json.dumps(row, ensure_ascii=False))
            path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
            compacted += 1
        except OSError:
            continue
    try:
        from .session_archive import prune

        prune()
    except Exception as exc:  # noqa: BLE001
        logging.warning("session archive prune failed: %s", exc)
    return {"ok": True, "compacted": compacted, "deleted": deleted}


def default_session_id(agent_name: str = "", run_id: str = "") -> str:
    if run_id.strip():
        return sanitize_session_id(run_id.strip())
    name = (agent_name or "second-brain-agent").strip() or "second-brain-agent"
    return sanitize_session_id(name)

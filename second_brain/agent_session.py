from __future__ import annotations

import json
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
    raw = (os.environ.get("SECOND_BRAIN_AGENT_HISTORY", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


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


def append_session_turn(
    session_id: str,
    messages: list[BaseMessage | dict[str, Any]],
    *,
    vault: Path | None = None,
    meta: dict[str, Any] | None = None,
) -> Path:
    path = session_path(session_id, vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    openai_msgs = convert_to_openai_messages(messages) if messages and isinstance(messages[0], BaseMessage) else list(messages)
    row = {
        "ts": _utc(),
        "session_id": sanitize_session_id(session_id),
        "messages": openai_msgs,
        "meta": meta or {},
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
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
        batch_chars = sum(_msg_chars(m) for m in batch if isinstance(m, dict))
        if collected and sum(_msg_chars(m) for m in collected) + batch_chars > budget:
            break
        collected = batch + collected
        if sum(_msg_chars(m) for m in collected) >= budget:
            break
    while collected and sum(_msg_chars(m) for m in collected) > budget:
        collected.pop(0)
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


def default_session_id(agent_name: str = "", run_id: str = "") -> str:
    if run_id.strip():
        return sanitize_session_id(run_id.strip())
    name = (agent_name or "second-brain-agent").strip() or "second-brain-agent"
    return sanitize_session_id(name)

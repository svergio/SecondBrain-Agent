from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import config
from .vault_rag import _fts_query

RETENTION_DAYS = 90
_TEXT_CAP = {"user": 1500, "assistant": 4000, "tool": 600}
# Run records only point at the result: the written card itself is already in the vault and vault-rag.
_RUN_TASK_CAP = 600
_RUN_ANSWER_CAP = 800
_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns(
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    agent TEXT,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    tool_name TEXT,
    UNIQUE(session_id, ts, role, text)
);
CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    text, content='turns', content_rowid='id', tokenize='unicode61'
);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_tri USING fts5(
    text, content='turns', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
    INSERT INTO turns_tri(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO turns_tri(turns_tri, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""


def db_path() -> Path:
    raw = (os.environ.get("AGENT_SESSIONS_DB") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (config.REPO_ROOT / "data" / "agent-sessions.db").resolve()


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _message_turn(msg: dict[str, Any]) -> tuple[str, str, str] | None:
    role = str(msg.get("role") or "")
    if role not in _TEXT_CAP:
        return None
    content = msg.get("content")
    if isinstance(content, list):
        content = " ".join(str(p.get("text") if isinstance(p, dict) else p) for p in content)
    text = str(content or "")
    if "[GC: compacted]" in text:
        return None
    tool_name = str(msg.get("name") or "")
    calls = msg.get("tool_calls") or []
    if calls:
        fns = [c.get("function") or c for c in calls if isinstance(c, dict)]
        tool_name = ",".join(str(f.get("name") or "") for f in fns)
        text += "\n" + "\n".join(f"{f.get('name')}({f.get('arguments') or f.get('args') or ''})" for f in fns)
    text = text.strip()[: _TEXT_CAP[role]]
    return (role, text, tool_name) if text else None


def _insert(conn: sqlite3.Connection, rows: Iterable[tuple[str, str, str, str, str, str]]) -> int:
    cur = conn.executemany(
        "INSERT OR IGNORE INTO turns(session_id, ts, agent, role, text, tool_name) VALUES (?, ?, ?, ?, ?, ?)",
        list(rows),
    )
    return cur.rowcount


def archive_jsonl_lines(lines: Iterable[str]) -> int:
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid, ts = str(row.get("session_id") or ""), str(row.get("ts") or _utc_now())
        agent = str((row.get("meta") or {}).get("agent_name") or "")
        for msg in row.get("messages") or []:
            turn = _message_turn(msg) if isinstance(msg, dict) else None
            if sid and turn:
                rows.append((sid, ts, agent, *turn))
    if not rows:
        return 0
    conn = connect()
    try:
        n = _insert(conn, rows)
        conn.commit()
        return n
    finally:
        conn.close()


def archive_run(session_id: str, agent: str, task: str, answer: str, tools: list[str], target_note: str = "") -> None:
    ts = _utc_now()
    head = f"target: {target_note}\n" if target_note else ""
    rows = [(session_id, ts, agent, "user", (head + task).strip()[:_RUN_TASK_CAP], "")]
    if answer.strip() or tools:
        rows.append((session_id, ts, agent, "assistant", answer.strip()[:_RUN_ANSWER_CAP] or "-", ",".join(tools)))
    conn = connect()
    try:
        _insert(conn, rows)
        conn.commit()
    finally:
        conn.close()


def prune(days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = connect()
    try:
        n = conn.execute("DELETE FROM turns WHERE ts < ?", (cutoff,)).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def search(query: str, k: int = 8) -> list[dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []
    queries = []
    if len(q) >= 3:
        queries.append(("turns_tri", '"' + q.replace('"', '""') + '"', 64))
    word = _fts_query(q)
    if word:
        queries.append(("turns_fts", word, 20))
    conn = connect()
    try:
        hits: dict[int, dict[str, Any]] = {}
        for table, match, snippet_tokens in queries:
            for r in conn.execute(
                f"SELECT t.id, t.session_id, t.ts, t.agent, t.role, t.tool_name, "
                f"snippet({table}, 0, '[', ']', '...', {snippet_tokens}) AS snippet "
                f"FROM {table} JOIN turns t ON t.id = {table}.rowid "
                f"WHERE {table} MATCH ? ORDER BY bm25({table}) LIMIT ?",
                (match, k),
            ):
                hits.setdefault(r["id"], dict(r))
            if len(hits) >= k:
                break
        return list(hits.values())[:k]
    finally:
        conn.close()

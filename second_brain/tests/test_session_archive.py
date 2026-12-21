from __future__ import annotations

import json
import os
import time

from second_brain import session_archive
from second_brain.agent_session import gc_agent_sessions, session_path


def _jsonl_turn(vault, sid: str, text: str, ts: str = "2026-12-21T10:00:00Z") -> None:
    path = session_path(sid, vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": ts,
        "session_id": sid,
        "messages": [{"role": "assistant", "content": text}],
        "meta": {"agent_name": "hybrid-planner"},
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def test_turn_expired_from_jsonl_is_found_by_search(tmp_path) -> None:
    _jsonl_turn(tmp_path, "planner-1", "Решили писать NL2SQL в карточку DataOpsShowcase")
    path = session_path("planner-1", tmp_path)
    old = time.time() - 48 * 3600
    os.utime(path, (old, old))

    assert gc_agent_sessions(tmp_path)["deleted"] == 1
    assert not path.exists()
    [hit] = session_archive.search("карточки NL2SQL", 5)
    assert (hit["session_id"], hit["agent"]) == ("planner-1", "hybrid-planner")


def test_path_substring_is_found_via_trigrams() -> None:
    session_archive.archive_run(
        "curate-write-x", "curate-write", "Synthesize", "ok", ["obsidian_patch"],
        target_note="Работа-DWH/DataOpsShowcase- NL2SQL прототип.md",
    )
    assert session_archive.search("OpsShowcase- NL2", 5)[0]["session_id"] == "curate-write-x"


def test_turns_older_than_retention_are_pruned(tmp_path) -> None:
    _jsonl_turn(tmp_path, "old", "старый ход про VRAM", ts="2026-01-01T00:00:00Z")
    _jsonl_turn(tmp_path, "new", "свежий ход про VRAM", ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    session_archive.archive_jsonl_lines(
        session_path(s, tmp_path).read_text(encoding="utf-8") for s in ("old", "new")
    )

    assert session_archive.prune() == 1
    assert [h["session_id"] for h in session_archive.search("VRAM", 5)] == ["new"]

"""wiki-write: pick_names that match nothing must fall back to pending, not no-op."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def test_wiki_write_pick_names_wiki_falls_back_to_pending(tmp_path: Path, monkeypatch) -> None:
    from second_brain.pipelines import wiki as w

    vault = Path(tmp_path)
    (vault / "Wiki" / "_machine").mkdir(parents=True)

    state = {
        "version": 1,
        "items": {
            "vllm": {
                "name": "vLLM",
                "status": "pending",
                "attempts": 0,
                "kind": "technology",
            },
            "hami": {
                "name": "HAMi",
                "status": "pending",
                "attempts": 0,
                "kind": "technology",
            },
        },
        "stats": {},
    }
    w.save_state(vault, state)

    written: list[str] = []

    def fake_write_one(
        _vault: Path,
        item: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        name = str(item.get("name") or "")
        written.append(name)
        return {
            "ok": True,
            "status": "written",
            "page": f"Wiki/{name}.md",
            "backend": "test",
            "latency_sec": 0.01,
            "schema_ok": True,
            "decisions": {"decision": "pass", "reasons": [], "disabled": True},
            "links": {},
        }

    monkeypatch.setattr(w, "write_one_hybrid", fake_write_one)
    monkeypatch.setattr(w, "searx_healthcheck", lambda: (True, "ok"))
    monkeypatch.setattr(w, "clear_search_down", lambda _v: None)
    monkeypatch.setattr(w, "_wiki_allow_delegate", lambda: False)
    monkeypatch.setattr(w, "search_is_running", lambda _v: False)
    monkeypatch.setattr(w.config, "chat_slots", lambda: 1)

    stats = w.run_wiki_write(
        vault,
        model="test-model",
        max_items=10,
        pause_ms=0,
        loop=False,
        pick_names=["Wiki"],
    )

    assert set(written) == {"vLLM", "HAMi"}
    assert int((stats or {}).get("written") or 0) == 2
    assert int((stats or {}).get("pending") or 0) == 0
    final = w.load_state(vault)
    assert final["items"]["vllm"]["status"] == "written"
    assert final["items"]["hami"]["status"] == "written"

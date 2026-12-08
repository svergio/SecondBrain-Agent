"""Build a large text bundle for Inkling hybrid planner (~256k ctx budget)."""

from __future__ import annotations

import json
from pathlib import Path

from .. import config
from ..tools import tool_vault_rag


def _env_int(name: str, default: int) -> int:
    raw = config.env(name, str(default))
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _read_tail(path: Path, max_bytes: int) -> str:
    if max_bytes <= 0 or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read().decode("utf-8", errors="replace")
        if size > max_bytes:
            data = "…[tail]\n" + data.split("\n", 1)[-1]
        return data
    except OSError:
        return ""


def _read_jsonl_tail(path: Path, max_lines: int) -> str:
    if max_lines <= 0 or not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _append_section(parts: list[str], title: str, body: str, budget: int) -> int:
    body = (body or "").strip()
    if not body:
        return budget
    block = f"\n### {title}\n\n{body}\n"
    if len(block) > budget:
        block = block[: max(0, budget - 20)] + "\n…[truncated]\n"
    parts.append(block)
    return budget - len(block)


def build_planner_context(vault: Path, *, metrics: dict | None = None) -> str:
    """Assemble vault context text within HYBRID_PLANNER_CTX_CHARS."""
    budget = _env_int("HYBRID_PLANNER_CTX_CHARS", 380_000)
    log_tail_kb = _env_int("HYBRID_PLANNER_LOG_TAIL_KB", 96)
    rag_k = _env_int("HYBRID_PLANNER_RAG_K", 8)
    parts: list[str] = ["# Planner context bundle"]

    pipe_log = vault / "Raw" / "_machine" / "log" / "current" / "pipeline.log"
    budget = _append_section(
        parts,
        "pipeline.log (tail)",
        _read_tail(pipe_log, log_tail_kb * 1024),
        budget,
    )

    research_log = vault / "Raw" / "_machine" / "log" / "current" / "hybrid-research.jsonl"
    budget = _append_section(
        parts,
        "hybrid-research.jsonl (tail)",
        _read_jsonl_tail(research_log, 40),
        budget,
    )

    live = vault / "Wiki" / "Pipeline — live.md"
    if live.is_file():
        try:
            live_body = live.read_text(encoding="utf-8", errors="replace")
            cap = min(len(live_body), 48_000, budget)
            budget = _append_section(parts, "Pipeline — live.md", live_body[:cap], budget)
        except OSError:
            pass

    status_log = vault / "Wiki" / "_machine" / "status.log"
    budget = _append_section(
        parts,
        "Wiki/_machine/status.log (tail)",
        _read_tail(status_log, 24 * 1024),
        budget,
    )

    if metrics:
        try:
            mini = json.dumps(metrics, ensure_ascii=False, indent=2)
            budget = _append_section(parts, "Metrics snapshot", mini, min(budget, 12_000))
        except (TypeError, ValueError):
            pass

    if budget > 800:
        try:
            from .promote import parse_promote_queued, queue_path

            qbody = queue_path(vault).read_text(encoding="utf-8", errors="replace") if queue_path(vault).is_file() else ""
            queued = [it["source"] for it in parse_promote_queued(qbody)[:12]]
            if queued:
                budget = _append_section(
                    parts,
                    "Promotion queue (queued sources)",
                    "\n".join(f"- `{s}`" for s in queued),
                    budget,
                )
        except Exception:
            pass
        try:
            from .wiki import load_state

            state = load_state(vault)
            pending = [
                (v.get("name") or k)
                for k, v in (state.get("items") or {}).items()
                if (v.get("status") or "") in ("pending", "failed")
            ]
            pending = sorted(set(str(n) for n in pending if n))[:15]
            if pending:
                budget = _append_section(
                    parts,
                    "Wiki pending (names)",
                    "\n".join(f"- {n}" for n in pending),
                    budget,
                )
        except Exception:
            pass

    if rag_k > 0 and budget > 2000:
        try:
            rag = tool_vault_rag(
                "pipeline backlog errors wiki pending distill promote",
                k=min(rag_k, 12),
            )
            budget = _append_section(parts, "vault_rag (backlog probe)", rag[: min(24_000, budget)], budget)
        except Exception as exc:  # noqa: BLE001
            budget = _append_section(parts, "vault_rag", f"(error: {exc})", budget)

    inbox = vault / "Raw" / "_machine" / "vlm-inbox"
    if inbox.is_dir() and budget > 500:
        names = sorted(p.name for p in inbox.iterdir() if p.is_file())[:30]
        if names:
            budget = _append_section(parts, "vlm-inbox files", "\n".join(f"- {n}" for n in names), budget)

    raw_dir = vault / "Raw"
    if raw_dir.is_dir() and budget > 1000:
        raw_files = sorted(
            p for p in raw_dir.glob("*.md") if p.is_file() and not p.name.startswith("_")
        )[:40]
        if raw_files:
            raw_lines = [f"- `Raw/{p.name}` ({p.stat().st_size} bytes)" for p in raw_files]
            budget = _append_section(
                parts,
                "Raw root candidates (for curate-raw / chat-clean)",
                "\n".join(raw_lines),
                budget,
            )

    text = "".join(parts)
    max_chars = _env_int("HYBRID_PLANNER_CTX_CHARS", 380_000)
    if len(text) > max_chars:
        text = text[: max_chars - 24] + "\n…[bundle truncated]\n"
    return text


def slim_metrics(snapshot: dict) -> dict:
    """Compact dict for planner JSON + bundle (not the full enrich blob)."""
    keys = (
        "searx",
        "omlx",
        "api_base",
        "api_base_source",
        "raw_stats",
        "wiki_stats",
        "promote_queued",
        "raw_remaining_flat",
        "distill_backlog",
        "root_bots",
        "busy",
        "planner_model",
        "planner_base",
        "vlm_inbox_count",
    )
    out = {k: snapshot[k] for k in keys if k in snapshot}
    return out
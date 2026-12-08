"""Deterministic chat-export cleaner (Cursor / Claude / promo) → Raw/_machine/cleaned/."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from ..thought_parse import (
    collapse_code_fences,
    extract_sys_meta,
    is_tool_only_turn,
    parse_export,
    rebuild_export_markdown,
    strip_grok_render,
)

# Cursor keeps a folder; other chatbots live flat under Raw/ as `{platform}-*.md`.
CURSOR_ROOT = "Raw/cursor"
CHATBOT_FILENAME_PREFIXES = (
    "chatgpt-",
    "claude-",
    "deepseek-",
    "grok-",
    "grok-x-",
    "copilot-",
    "perplexity-",
    "vibecoding-",
    "chat-export-promo-",
)
# Back-compat for CLI --prefix Raw/cursor|Raw/claude|…
EXPORT_ROOTS = (CURSOR_ROOT, "Raw")

PLATFORM_BY_PREFIX = {
    CURSOR_ROOT: "cursor",
}


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "chat-clean-state.json"


def load_state(vault: Path) -> dict[str, Any]:
    path = state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}, "by_chat_id": {}, "stats": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(vault: Path, state: dict[str, Any]) -> None:
    counts: dict[str, int] = {}
    for item in state.get("items", {}).values():
        st = str(item.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1
    state["stats"] = counts
    state["updated_at"] = now_utc()
    path = state_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def platform_from_filename(name: str) -> str | None:
    lower = name.lower()
    # longest prefix first (grok-x before grok)
    for pref in sorted(CHATBOT_FILENAME_PREFIXES, key=len, reverse=True):
        if lower.startswith(pref):
            return pref.rstrip("-")
    return None


def _profile_for(plat: str) -> str:
    """Cleaner profile: cursor | claude | promo."""
    p = (plat or "").lower()
    if p == "cursor":
        return "cursor"
    if p == "claude":
        return "claude"
    return "promo"


def detect_platform(rel: str, meta: dict[str, str] | None = None) -> str:
    meta = meta or {}
    plat = str(meta.get("platform") or "").strip().lower()
    if plat:
        return _profile_for(plat)
    if rel.startswith(CURSOR_ROOT + "/") or rel == CURSOR_ROOT:
        return "cursor"
    from_name = platform_from_filename(Path(rel).name)
    if from_name:
        return _profile_for(from_name)
    for prefix, name_plat in PLATFORM_BY_PREFIX.items():
        if rel.startswith(prefix + "/") or rel == prefix:
            return name_plat
    return "unknown"


def _is_export_candidate(rel: str, path: Path) -> bool:
    if path.name.startswith("_"):
        return False
    if rel.startswith(CURSOR_ROOT + "/") or rel == CURSOR_ROOT:
        return path.suffix.lower() == ".md"
    # Flat chatbot dumps directly under Raw/
    if path.parent.name == "Raw" and platform_from_filename(path.name):
        return True
    return False


def iter_export_sources(
    vault: Path,
    *,
    force: bool,
    prefixes: list[str] | None,
    state: dict[str, Any],
) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()

    def _maybe_add(path: Path) -> None:
        if not path.is_file():
            return
        rel = path.relative_to(vault).as_posix()
        if rel in seen or not _is_export_candidate(rel, path):
            return
        if prefixes:
            ok = any(rel.startswith(p.rstrip("/") + "/") or rel.startswith(p) or Path(rel).name.startswith(p) for p in prefixes)
            # also allow --prefix Raw/claude meaning filename claude-
            if not ok:
                for p in prefixes:
                    token = p.rstrip("/").split("/")[-1]
                    if path.name.startswith(token + "-") or (token == "cursor" and rel.startswith(CURSOR_ROOT)):
                        ok = True
                        break
            if not ok:
                return
        seen.add(rel)
        item = state.get("items", {}).get(rel)
        if force or not item or item.get("status") in {"failed", "pending"}:
            out.append(path)
            return
        current = sha1_text(path.read_text(encoding="utf-8", errors="replace"))
        if item.get("sha1") != current:
            out.append(path)

    if prefixes:
        for prefix in prefixes:
            root = vault / prefix
            if root.is_dir():
                for path in root.rglob("*.md"):
                    _maybe_add(path)
            elif root.is_file():
                _maybe_add(root)
        # filename-prefix style: --prefix claude / chatgpt
        raw_root = vault / "Raw"
        if raw_root.is_dir():
            for path in raw_root.glob("*.md"):
                _maybe_add(path)
            cursor = raw_root / "cursor"
            if cursor.is_dir():
                for path in cursor.rglob("*.md"):
                    _maybe_add(path)
    else:
        raw_root = vault / "Raw"
        if raw_root.is_dir():
            for path in raw_root.glob("*.md"):
                _maybe_add(path)
            cursor = raw_root / "cursor"
            if cursor.is_dir():
                for path in cursor.rglob("*.md"):
                    _maybe_add(path)
    return sorted(out)


def _clean_turn_text(text: str, *, platform: str) -> str:
    body = strip_grok_render(text or "")
    if platform == "cursor":
        body = collapse_code_fences(body, mode="omit")
        # Drop leftover lone tool markers inside prose blocks.
        body = re.sub(r"(?m)^\[tool:[^\]]+\]\s*\n?", "", body)
    elif platform == "claude":
        body = collapse_code_fences(body, mode="omit") if body.count("```") > 4 else body
    # promo: keep fences
    return body.strip()


def clean_export_text(raw: str, *, platform: str) -> tuple[str, dict[str, Any]]:
    meta = extract_sys_meta(raw)
    parsed = parse_export(raw)
    cleaned_turns: list[dict[str, Any]] = []
    dropped_tools = 0
    dropped_empty = 0
    for turn in parsed.get("turns") or []:
        role = str(turn.get("role") or "")
        text = str(turn.get("text_clean") or turn.get("text") or "")
        if role == "assistant" and platform == "cursor" and is_tool_only_turn(text):
            dropped_tools += 1
            continue
        cleaned = _clean_turn_text(text, platform=platform)
        if not cleaned:
            dropped_empty += 1
            continue
        # Skip assistant turns that became only omit stubs with no prose.
        if (
            platform == "cursor"
            and role == "assistant"
            and re.fullmatch(r"(?:\s*\[code omitted:[^\]]+\]\s*)+", cleaned)
        ):
            dropped_empty += 1
            continue
        cleaned_turns.append(
            {
                **turn,
                "text": cleaned,
                "text_clean": cleaned,
            }
        )
    out_md = rebuild_export_markdown(meta, cleaned_turns)
    stats = {
        "turns_in": len(parsed.get("turns") or []),
        "turns_out": len(cleaned_turns),
        "dropped_tools": dropped_tools,
        "dropped_empty": dropped_empty,
        "chars_in": len(raw or ""),
        "chars_out": len(out_md),
    }
    return out_md, stats


def cleaned_rel_for(source_rel: str, platform: str) -> str:
    stem = Path(source_rel).stem
    return f"Raw/_machine/cleaned/{platform}/{stem}.md"


def run_chat_clean(
    vault: Path,
    *,
    prefixes: list[str] | None = None,
    max_files: int = 0,
    force: bool = False,
) -> dict[str, Any]:
    state = load_state(vault)
    sources = iter_export_sources(vault, force=force, prefixes=prefixes, state=state)
    if max_files and max_files > 0:
        sources = sources[:max_files]

    processed = 0
    skipped_dup = 0
    failed = 0
    results: list[dict[str, Any]] = []

    for path in sources:
        rel = path.relative_to(vault).as_posix()
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            digest = sha1_text(raw)
            meta = extract_sys_meta(raw)
            platform = detect_platform(rel, meta)
            chat_id = str(meta.get("chat_id") or "").strip()

            # Dedup by chat_id: keep first successful clean; later dups → skipped.
            if chat_id:
                prev = (state.get("by_chat_id") or {}).get(chat_id)
                if prev and prev.get("source_rel") != rel and prev.get("status") == "cleaned" and not force:
                    state.setdefault("items", {})[rel] = {
                        "status": "skipped_dup",
                        "sha1": digest,
                        "chat_id": chat_id,
                        "canonical": prev.get("source_rel"),
                        "platform": platform,
                        "updated_at": now_utc(),
                    }
                    skipped_dup += 1
                    results.append({"source": rel, "status": "skipped_dup", "canonical": prev.get("source_rel")})
                    continue

            cleaned_md, stats = clean_export_text(raw, platform=platform)
            out_rel = cleaned_rel_for(rel, platform)
            out_path = vault / out_rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(cleaned_md, encoding="utf-8")

            item = {
                "status": "cleaned",
                "sha1": digest,
                "platform": platform,
                "chat_id": chat_id or None,
                "cleaned_rel": out_rel,
                "chars_in": stats["chars_in"],
                "chars_out": stats["chars_out"],
                "turns_in": stats["turns_in"],
                "turns_out": stats["turns_out"],
                "dropped_tools": stats["dropped_tools"],
                "updated_at": now_utc(),
            }
            state.setdefault("items", {})[rel] = item
            if chat_id:
                state.setdefault("by_chat_id", {})[chat_id] = {
                    "source_rel": rel,
                    "cleaned_rel": out_rel,
                    "status": "cleaned",
                }
            processed += 1
            results.append({"source": rel, "status": "cleaned", "cleaned_rel": out_rel, **stats})
            logging.info(
                "chat-clean %s → %s in=%s out=%s tools_drop=%s",
                rel,
                out_rel,
                stats["chars_in"],
                stats["chars_out"],
                stats["dropped_tools"],
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logging.exception("chat-clean failed %s", rel)
            state.setdefault("items", {})[rel] = {
                "status": "failed",
                "error": str(exc),
                "updated_at": now_utc(),
            }
            results.append({"source": rel, "status": "failed", "error": str(exc)})

    save_state(vault, state)
    return {
        "ok": failed == 0,
        "processed": processed,
        "skipped_dup": skipped_dup,
        "failed": failed,
        "remaining": max(0, len(iter_export_sources(vault, force=False, prefixes=prefixes, state=state))),
        "items": results,
    }

"""LLM distill: cleaned chat-export → knowledge cards in Raw/_machine/distilled/."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from ..llm import extract_message_text, make_chat_openai

from .. import config
from ..gpu_lock import acquire_gpu
from ..thought_parse import extract_sys_meta

CHUNK_CHARS = 10_000
CARD_SPLIT_RE = re.compile(r"\n---\n")
H1_RE = re.compile(r"(?m)^#\s+.+")


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def state_path(vault: Path) -> Path:
    return vault / "Raw" / "_machine" / "chat-distill-state.json"


def load_state(vault: Path) -> dict[str, Any]:
    path = state_path(vault)
    if not path.exists():
        return {"version": 1, "items": {}, "stats": {}}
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


def _platform_from_cleaned_rel(rel: str) -> str:
    # Raw/_machine/cleaned/{platform}/stem.md
    parts = Path(rel).parts
    try:
        idx = parts.index("cleaned")
        return parts[idx + 1]
    except (ValueError, IndexError):
        return "unknown"


def iter_cleaned_sources(
    vault: Path,
    *,
    force: bool,
    prefixes: list[str] | None,
    state: dict[str, Any],
) -> list[Path]:
    root = vault / "Raw" / "_machine" / "cleaned"
    if not root.is_dir():
        return []
    out: list[Path] = []
    for path in root.rglob("*.md"):
        if path.name.startswith("_"):
            continue
        rel = path.relative_to(vault).as_posix()
        if prefixes:
            ok = any(rel.startswith(p.rstrip("/") + "/") or rel.startswith(p) for p in prefixes)
            if not ok:
                continue
        item = state.get("items", {}).get(rel)
        if force or not item or item.get("status") in {"failed", "pending"}:
            out.append(path)
            continue
        current = sha1_text(path.read_text(encoding="utf-8", errors="replace"))
        if item.get("sha1") != current:
            out.append(path)
    return sorted(out)


def _chunk_text(text: str, *, limit: int = CHUNK_CHARS) -> list[str]:
    body = text or ""
    if len(body) <= limit:
        return [body]
    chunks: list[str] = []
    # Prefer splitting on export fences.
    parts = re.split(r"(?=```md\s*\n)", body)
    buf = ""
    for part in parts:
        if not part:
            continue
        if buf and len(buf) + len(part) > limit:
            chunks.append(buf)
            buf = part
        else:
            buf += part
    if buf:
        chunks.append(buf)
    # Hard-split leftovers still too big.
    final: list[str] = []
    for ch in chunks:
        if len(ch) <= limit:
            final.append(ch)
            continue
        for i in range(0, len(ch), limit):
            final.append(ch[i : i + limit])
    return final or [body[:limit]]


def _invoke_distill(
    *,
    model: str,
    max_tokens: int,
    cleaned_rel: str,
    source_rel: str,
    platform: str,
    chat_id: str,
    chunk: str,
    chunk_i: int,
    chunk_n: int,
) -> str:
    system = config.load_prompt("chat_distill.md")
    user = f"""\
cleaned_rel: {cleaned_rel}
source_rel: {source_rel}
platform: {platform}
chat_id: {chat_id or "(none)"}
chunk: {chunk_i + 1}/{chunk_n}

Identify the exact technical domain, stack, and architectural concepts in CLEANED_CHAT first to prime domain experts, then distill standalone knowledge cards.

CLEANED_CHAT:
<data source="{cleaned_rel}">
{chunk}
</data>
"""
    llm = make_chat_openai(
        model,
        temperature=0.2,
        max_tokens=config.pipeline_max_tokens("chat_distill", default=max_tokens or 1600),
        timeout=config.provider_timeout_sec(),
        max_retries=1,
    )
    resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
    content = extract_message_text(resp).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:markdown|md)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    return content.strip()


def _split_cards(blob: str) -> list[str]:
    text = (blob or "").strip()
    if not text or text.upper() == "NO_CARDS":
        return []
    parts = [p.strip() for p in CARD_SPLIT_RE.split(text) if p.strip()]
    cards: list[str] = []
    for part in parts:
        if not H1_RE.search(part):
            continue
        has_ru = "## Тип" in part or "## Суть" in part
        has_en = "## Type" in part or "## Essence" in part
        if not has_ru and not has_en:
            # soft accept if at least H1 + some body
            if len(part) < 40:
                continue
        cards.append(part if part.endswith("\n") else part + "\n")
    return cards


def _dedupe_cards(cards: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for card in cards:
        m = H1_RE.search(card)
        title = (m.group(0) if m else card[:80]).strip().lower()
        key = re.sub(r"\s+", " ", title)
        if key in seen:
            continue
        seen.add(key)
        out.append(card)
    return out


def _ensure_source_footer(card: str, *, platform: str, chat_id: str, cleaned_rel: str, source_rel: str) -> str:
    body = card.rstrip() + "\n"
    if "## Источник" not in body:
        body += (
            "\n## Источник\n"
            f"- platform: {platform}\n"
            f"- chat_id: {chat_id or '(none)'}\n"
            f"- cleaned: `{cleaned_rel}`\n"
            f"- original: `{source_rel}`\n"
        )
    return body


def distill_one(
    vault: Path,
    cleaned_path: Path,
    *,
    model: str,
    max_tokens: int,
    source_rel_hint: str | None = None,
) -> dict[str, Any]:
    cleaned_rel = cleaned_path.relative_to(vault).as_posix()
    raw = cleaned_path.read_text(encoding="utf-8", errors="replace")
    meta = extract_sys_meta(raw)
    platform = _platform_from_cleaned_rel(cleaned_rel)
    if meta.get("platform"):
        p = meta["platform"].strip().lower()
        if p in {"cursor", "claude"}:
            platform = p
        elif p in {"chatgpt", "grok", "copilot"}:
            platform = "promo"
    chat_id = str(meta.get("chat_id") or "").strip()
    source_rel = source_rel_hint or str(meta.get("source") or "").strip() or cleaned_rel

    chunks = _chunk_text(raw)
    all_cards: list[str] = []
    for i, chunk in enumerate(chunks):
        blob = _invoke_distill(
            model=model,
            max_tokens=max_tokens,
            cleaned_rel=cleaned_rel,
            source_rel=source_rel,
            platform=platform,
            chat_id=chat_id,
            chunk=chunk,
            chunk_i=i,
            chunk_n=len(chunks),
        )
        all_cards.extend(_split_cards(blob))
    cards = _dedupe_cards(all_cards)

    written: list[str] = []
    stem = Path(cleaned_rel).stem
    out_dir = vault / "Raw" / "_machine" / "distilled" / platform
    out_dir.mkdir(parents=True, exist_ok=True)
    for k, card in enumerate(cards, start=1):
        body = _ensure_source_footer(
            card, platform=platform, chat_id=chat_id, cleaned_rel=cleaned_rel, source_rel=source_rel
        )
        out_rel = f"Raw/_machine/distilled/{platform}/{stem}--{k}.md"
        (vault / out_rel).write_text(body, encoding="utf-8")
        written.append(out_rel)

    return {
        "ok": True,
        "cleaned_rel": cleaned_rel,
        "platform": platform,
        "chat_id": chat_id or None,
        "chunks": len(chunks),
        "cards": len(written),
        "distilled_rels": written,
        "status": "distilled" if written else "empty",
    }


def run_chat_distill(
    vault: Path,
    *,
    model: str,
    prefixes: list[str] | None = None,
    max_files: int = 0,
    max_tokens: int = 1600,
    force: bool = False,
    clean_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .chat_clean import load_state as load_clean_state

    lock = acquire_gpu(vault, "chat-distill")
    state = load_state(vault)
    cstate = clean_state if clean_state is not None else load_clean_state(vault)
    # Map cleaned_rel → original source_rel
    cleaned_to_source: dict[str, str] = {}
    for src_rel, item in (cstate.get("items") or {}).items():
        crel = item.get("cleaned_rel")
        if crel:
            cleaned_to_source[str(crel)] = str(src_rel)

    sources = iter_cleaned_sources(vault, force=force, prefixes=prefixes, state=state)
    if max_files and max_files > 0:
        sources = sources[:max_files]

    processed = 0
    empty = 0
    failed = 0
    results: list[dict[str, Any]] = []
    try:
        for path in sources:
            rel = path.relative_to(vault).as_posix()
            try:
                digest = sha1_text(path.read_text(encoding="utf-8", errors="replace"))
                out = distill_one(
                    vault,
                    path,
                    model=model,
                    max_tokens=max_tokens,
                    source_rel_hint=cleaned_to_source.get(rel),
                )
                item = {
                    "status": out["status"],
                    "sha1": digest,
                    "platform": out.get("platform"),
                    "chat_id": out.get("chat_id"),
                    "distilled_rels": out.get("distilled_rels") or [],
                    "cards": out.get("cards") or 0,
                    "chunks": out.get("chunks") or 1,
                    "updated_at": now_utc(),
                }
                state.setdefault("items", {})[rel] = item
                if out["status"] == "empty":
                    empty += 1
                else:
                    processed += 1
                results.append({"cleaned": rel, **out})
                logging.info(
                    "chat-distill %s cards=%s chunks=%s",
                    rel,
                    out.get("cards"),
                    out.get("chunks"),
                )
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logging.exception("chat-distill failed %s", rel)
                state.setdefault("items", {})[rel] = {
                    "status": "failed",
                    "error": str(exc),
                    "updated_at": now_utc(),
                }
                results.append({"cleaned": rel, "status": "failed", "error": str(exc)})
    finally:
        lock.release()
        save_state(vault, state)

    return {
        "ok": failed == 0,
        "processed": processed,
        "empty": empty,
        "failed": failed,
        "remaining": max(0, len(iter_cleaned_sources(vault, force=False, prefixes=prefixes, state=state))),
        "items": results,
    }

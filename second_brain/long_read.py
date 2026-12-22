from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage

from . import config

log = logging.getLogger(__name__)

FOLD_PREFIX = "[folded "
FOLD_TRIGGER = 0.5
FOLD_TARGET = 0.3
FOLD_MIN_CHARS = 1200
FOLD_BATCH = 4
STORE_MAX = 600
CHUNK_CHARS = 12_000
CHUNK_OVERLAP = 400
MAX_CHUNKS = 60
MAX_GLOB_FILES = 40
READER_MAX_TOKENS = 700
EVIDENCE_MAX_CHARS = 9000

_store: OrderedDict[str, str] = OrderedDict()
_store_lock = threading.Lock()


def remember(text: str) -> str:
    handle = hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:10]
    with _store_lock:
        _store[handle] = text
        _store.move_to_end(handle)
        while len(_store) > STORE_MAX:
            _store.popitem(last=False)
    return handle


def recall(handle: str, offset: int = 0, max_chars: int = 12_000) -> str:
    with _store_lock:
        text = _store.get((handle or "").strip().lstrip("#"))
    if text is None:
        return f"recall: unknown handle {handle!r} (only this run's folded outputs are kept)"
    start = max(0, min(int(offset or 0), len(text)))
    end = min(len(text), start + max(500, int(max_chars or 12_000)))
    more = f"\n...[{start}-{end} of {len(text)} chars; recall(handle=\"{handle}\", offset={end}) for more]" if end < len(text) else ""
    return text[start:end] + more


def _est_tokens(chars: int) -> int:
    from .chat_slots import estimate_prompt_tokens

    return estimate_prompt_tokens(chars)


def _stub(m: ToolMessage, content: str) -> str:
    handle = remember(content)
    head = " ".join(content[:240].split())
    return f"{FOLD_PREFIX}#{handle} tool={getattr(m, 'name', '') or '?'} chars={len(content)}] {head} ... recall(handle=\"{handle}\") for the full text"


def fold_tool_messages(messages: list[Any], *, model_limit: int, protect_recent: int = 4) -> list[Any]:
    # Folds are recomputed from the unfolded history on every call, so the fold boundary only moves
    # in FOLD_BATCH steps: each move rewrites the prefix and invalidates the provider KV cache.
    total = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
    if _est_tokens(total) < model_limit * FOLD_TRIGGER:
        return messages
    target_chars = int(model_limit * FOLD_TARGET * 2.5)
    cutoff = max(0, len(messages) - max(1, protect_recent))
    out = list(messages)
    folded = 0
    for i in range(cutoff):
        if total <= target_chars and folded % FOLD_BATCH == 0:
            break
        m = out[i]
        content = m.content if isinstance(m, ToolMessage) and isinstance(m.content, str) else ""
        if len(content) < FOLD_MIN_CHARS or content.startswith(FOLD_PREFIX):
            continue
        stub = _stub(m, content)
        out[i] = m.model_copy(update={"content": stub})
        total -= len(content) - len(stub)
        folded += 1
    if folded:
        log.info("[fold] folded=%s est_tokens=%s limit=%s", folded, _est_tokens(total), model_limit)
    return out


def reader_model(parent_model: str = "") -> str:
    # MainW llama-swap keeps one model in VRAM: a reader on any other model forces a rotate.
    return (config.env("SECOND_BRAIN_READER_MODEL", "") or parent_model or config.decision_model()).strip()


def _split_sources(sources: Any) -> list[str]:
    if isinstance(sources, (list, tuple)):
        items = [str(s) for s in sources]
    else:
        items = re.split(r"[\n,]", str(sources or ""))
    return [s.strip() for s in items if s.strip()]


_BINARY_SUFFIXES = {
    ".pdf", ".docx", ".doc", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".zip", ".gz", ".7z", ".xlsx", ".pptx", ".bin",
}


def _skip_unread_rel(rel: str) -> bool:
    from .safety import is_protected_vault_rel

    return is_protected_vault_rel(rel) or "/_machine/" in f"/{rel}/"


def _read_text_file(path: Path) -> str | None:
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw.strip() or b"\x00" in raw[:8192]:
        return None
    text = raw.decode("utf-8", errors="replace")
    if not text.strip() or text.count("\ufffd") > max(8, len(text) // 10):
        return None
    return text


def _collect_text_rels(vault: Path, paths: list[Path]) -> list[str]:
    rels = []
    for p in paths:
        try:
            rel = p.resolve().relative_to(vault).as_posix()
        except ValueError:
            continue
        if _skip_unread_rel(rel) or _read_text_file(p) is None:
            continue
        rels.append(rel)
    return rels


def _load_source(src: str) -> tuple[list[tuple[str, str]], int]:
    from .tools import _vault_fs_path, tool_fetch_url

    if src.startswith(("http://", "https://")):
        return [(src, tool_fetch_url(src, 24_000))], 0
    vault = config.vault_root().resolve()
    src = src.lstrip("/")
    extra = 0
    if any(c in src for c in "*?["):
        rels = _collect_text_rels(vault, [p for p in sorted(vault.glob(src)) if p.is_file()])
        extra = max(0, len(rels) - MAX_GLOB_FILES)
        rels = rels[:MAX_GLOB_FILES]
    else:
        _v, path = _vault_fs_path(src)
        if path.is_dir():
            rels = _collect_text_rels(vault, [p for p in sorted(path.rglob("*")) if p.is_file()])
            extra = max(0, len(rels) - MAX_GLOB_FILES)
            rels = rels[:MAX_GLOB_FILES]
        else:
            rels = [src]
    docs = []
    for rel in rels:
        if _skip_unread_rel(rel):
            continue
        _v, path = _vault_fs_path(rel)
        if not path.is_file():
            continue
        text = _read_text_file(path)
        if text is not None:
            docs.append((rel, text))
    return docs, extra


def _chunks(text: str, size: int) -> list[tuple[int, str]]:
    step = max(1000, size - CHUNK_OVERLAP)
    # A start inside the previous chunk's overlap would yield a chunk with no new text.
    return [(i, text[i : i + size]) for i in range(0, max(1, len(text) - CHUNK_OVERLAP), step)]


_READER_SYSTEM = (
    "You read ONE chunk of a longer document for a lead agent. Answer only from the chunk. "
    'Return JSON: {"relevant": true|false, "evidence": [{"quote": "<exact text copied from the chunk, '
    'max 300 chars>", "note": "<what it answers, max 120 chars>"}]}. At most 5 items. '
    'No relevant text -> {"relevant": false, "evidence": []}.'
)


def _flat(s: str) -> str:
    return " ".join(s.split()).casefold()


def _read_chunk(model: str, question: str, src: str, start: int, chunk: str) -> list[dict[str, str]]:
    from langchain_core.messages import HumanMessage, SystemMessage

    from .llm import extract_message_text, make_chat_openai

    llm = make_chat_openai(model, thinking=False, temperature=0.0, max_tokens=READER_MAX_TOKENS, max_retries=1)
    resp = llm.invoke(
        [SystemMessage(content=_READER_SYSTEM), HumanMessage(content=f"QUESTION: {question}\n\nCHUNK:\n{chunk}")]
    )
    raw = extract_message_text(resp, model=model, phase="scan-docs-reader") or ""
    m = re.search(r"\{.*\}", raw, re.S)
    data = json.loads(m.group(0)) if m else {}
    flat_chunk = _flat(chunk)
    found = []
    for ev in data.get("evidence") or []:
        quote = str((ev or {}).get("quote") or "").strip()
        # Readers are small and frozen: keep only quotes that really occur in the chunk.
        if quote and _flat(quote) in flat_chunk:
            found.append({"loc": f"{src}@{start}", "quote": quote[:300], "note": str(ev.get("note") or "")[:120]})
    return found


def scan_docs(question: str, sources: Any, chunk_chars: int = CHUNK_CHARS, *, parent_model: str = "") -> str:
    from .chat_slots import _slots_n, active_chat_count

    question = (question or "").strip()
    if not question:
        return "scan_docs: question is required"
    size = max(4000, min(int(chunk_chars or CHUNK_CHARS), 24_000))
    jobs: list[tuple[str, int, str]] = []
    missing = []
    files_over = 0
    for src in _split_sources(sources):
        try:
            docs, extra = _load_source(src)
        except (OSError, ValueError):
            docs, extra = [], 0
        files_over += extra
        if not docs:
            missing.append(src)
        for name, text in docs:
            jobs += [(name, start, chunk) for start, chunk in _chunks(text, size)]
    if not jobs:
        msg = f"scan_docs: nothing to read (missing: {', '.join(missing) or 'no sources'})"
        if files_over:
            msg += f"\n...[{files_over} files over the {MAX_GLOB_FILES}-file cap not read; narrow sources]"
        return msg
    skipped = len(jobs) - MAX_CHUNKS
    jobs = jobs[:MAX_CHUNKS]
    model = reader_model(parent_model)
    workers = max(1, _slots_n() - active_chat_count())
    errors: list[str] = []

    def run(job: tuple[str, int, str]) -> list[dict[str, str]]:
        try:
            return _read_chunk(model, question, *job)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{job[0]}@{job[1]}: {type(exc).__name__}")
            return []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, jobs))
    evidence = []
    seen_quotes: set[tuple[str, str]] = set()
    for ev in (item for res in results for item in res):
        key = (ev["loc"].rsplit("@", 1)[0], _flat(ev["quote"]))
        if key in seen_quotes:
            continue
        seen_quotes.add(key)
        evidence.append(ev)
    lines = [
        f"scan_docs question={question!r} chunks={len(jobs)} relevant={sum(1 for r in results if r)} "
        f"evidence={len(evidence)} reader={model}"
    ]
    for ev in evidence:
        line = f"- [{ev['loc']}] \"{ev['quote']}\"" + (f" — {ev['note']}" if ev["note"] else "")
        if sum(len(x) for x in lines) + len(line) > EVIDENCE_MAX_CHARS:
            lines.append(f"...[{len(evidence)} items total; narrow the question or sources]")
            break
        lines.append(line)
    if not evidence:
        lines.append("(no evidence in any chunk; rephrase the question or widen sources)")
    if skipped > 0:
        lines.append(f"...[{skipped} chunks over the {MAX_CHUNKS}-chunk cap not read; narrow sources]")
    if files_over:
        lines.append(f"...[{files_over} files over the {MAX_GLOB_FILES}-file cap not read; narrow sources]")
    if missing:
        lines.append(f"missing sources: {', '.join(missing)}")
    if errors:
        lines.append(f"reader errors: {', '.join(errors[:5])}")
    return "\n".join(lines)

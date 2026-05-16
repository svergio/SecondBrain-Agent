from __future__ import annotations

import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import frontmatter

from agents.secondbrain.config import SecondBrainConfig, load_config
from shared.llm_backend import chat_text
from shared.llm_json import extract_json_object
from shared.paths import is_relative_to, slugify
from shared.rag_context import retrieve_vault_context_block


LOGGER = logging.getLogger(__name__)


def _read_rules(config: SecondBrainConfig) -> str:
    if not config.rules_path.exists():
        raise FileNotFoundError(f"Rules file not found: {config.rules_path}")
    return config.rules_path.read_text(encoding="utf-8")


def _extract_text_chunks_from_json(value: Any) -> list[str]:
    chunks: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and key.lower() in {"content", "text", "message", "messages", "body"}:
                chunks.append(item)
            chunks.extend(_extract_text_chunks_from_json(item))
    elif isinstance(value, list):
        for item in value:
            chunks.extend(_extract_text_chunks_from_json(item))
    elif isinstance(value, str):
        chunks.append(value)
    return chunks


def _read_source_text(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix in {".md", ".txt"}:
        return file_path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".json":
        raw = file_path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        chunks = [chunk.strip() for chunk in _extract_text_chunks_from_json(parsed) if chunk.strip()]
        if chunks:
            return "\n\n".join(chunks)
        return raw
    raise ValueError(f"Unsupported file extension: {file_path.suffix}")


def _note_destination(config: SecondBrainConfig, folder: str) -> Path:
    normalized = folder.strip().lower()
    if normalized == "projects":
        return config.projects_dir
    if normalized == "mocs":
        return config.mocs_dir
    if normalized == "research":
        return config.research_dir
    return config.wiki_root


def _unique_note_path(base_dir: Path, slug: str) -> Path:
    candidate = base_dir / f"{slug}.md"
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return base_dir / f"{slug}-{stamp}.md"


def _read_scan_summary(config: SecondBrainConfig) -> dict[str, Any]:
    path = config.system_scan_summary_path
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _compress_text(text: str, *, max_chars: int) -> str:
    compact = re.sub(r"\s+", " ", text.strip())
    if len(compact) <= max_chars:
        return compact
    return compact[:max_chars].rstrip() + " ..."


def _load_recent_note_snippets(directory: Path, *, limit: int) -> list[str]:
    if not directory.exists():
        return []
    snippets: list[str] = []
    candidates = sorted(
        (item for item in directory.glob("*.md") if item.is_file()),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for path in candidates[:limit]:
        try:
            post = frontmatter.load(path)
        except Exception:
            continue
        title = str(post.metadata.get("title", path.stem)).strip() or path.stem
        tags = post.metadata.get("tags", [])
        if isinstance(tags, list):
            tags_text = ", ".join(str(tag) for tag in tags[:6] if str(tag).strip())
        else:
            tags_text = ""
        excerpt = _compress_text(str(post.content), max_chars=260)
        line = f"- {title} [{path.stem}]"
        if tags_text:
            line += f" tags: {tags_text}"
        if excerpt:
            line += f" summary: {excerpt}"
        snippets.append(line)
    return snippets


def _render_context(config: SecondBrainConfig, *, source_hint: str = "") -> str:
    summary = _read_scan_summary(config)
    summary_lines: list[str] = []
    if summary:
        summary_lines = [
            f"- mode: {summary.get('mode', '')}",
            f"- files_scanned: {summary.get('files_scanned', 0)}",
            f"- directories_scanned: {summary.get('directories_scanned', 0)}",
            f"- notes_written: {summary.get('notes_written', 0)}",
            f"- finished_at: {summary.get('finished_at', '')}",
        ]
    else:
        summary_lines = ["- scan summary unavailable"]

    system_notes = _load_recent_note_snippets(config.wiki_system_dir, limit=config.context_note_limit)
    research_notes = _load_recent_note_snippets(config.research_dir, limit=config.context_note_limit)

    base = (
        "System scan summary:\n"
        + "\n".join(summary_lines)
        + "\n\nRecent System notes:\n"
        + ("\n".join(system_notes) if system_notes else "- no recent notes")
        + "\n\nRecent Research notes:\n"
        + ("\n".join(research_notes) if research_notes else "- no recent notes")
    )
    query = source_hint.strip() or "second brain vault system research notes"
    rag_block = retrieve_vault_context_block(query, options=config.rag_context)
    if rag_block:
        return base + "\n\n" + rag_block
    return base


def _render_prompt(
    source_path: Path,
    source_text: str,
    config: SecondBrainConfig,
    *,
    context_block: str,
    chunk_index: int | None = None,
    total_chunks: int | None = None,
    research_mode: bool = False,
) -> str:
    max_chars = config.research_max_chars_per_call if research_mode else config.max_chars_per_call
    limited_text = source_text[:max_chars]
    chunk_marker = ""
    if chunk_index is not None and total_chunks is not None:
        chunk_marker = f"Chunk {chunk_index}/{total_chunks}. Keep atomicity for this chunk.\n"
    mode_hint = "research" if research_mode else "general"
    return (
        "Create a structured Obsidian note from the source data.\n"
        "Return strict JSON with keys: title, slug, folder, tags, body_markdown, related_slugs.\n"
        "Use folder value from: wiki, MOCs, Projects.\n"
        "Use System context only as supporting links and prioritization hints.\n"
        f"Processing mode: {mode_hint}\n"
        f"{chunk_marker}"
        f"Source path: {source_path}\n\n"
        "System context:\n"
        f"{context_block}\n\n"
        "Source content:\n"
        f"{limited_text}"
    )


def _write_note(
    parsed: dict[str, Any],
    source_path: Path,
    config: SecondBrainConfig,
    *,
    forced_folder: str | None = None,
) -> Path:
    title = str(parsed.get("title", "Untitled Note")).strip() or "Untitled Note"
    slug = slugify(str(parsed.get("slug", "")) or title)
    folder = forced_folder or str(parsed.get("folder", "wiki"))
    tags = parsed.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    body = str(parsed.get("body_markdown", "")).strip() or "No summary was generated."

    destination_dir = _note_destination(config, folder)
    destination_dir.mkdir(parents=True, exist_ok=True)
    note_path = _unique_note_path(destination_dir, slug)

    metadata = {
        "title": title,
        "tags": tags,
        "source_file": str(source_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    post = frontmatter.Post(body, **metadata)
    note_path.write_text(frontmatter.dumps(post), encoding="utf-8")
    return note_path


def _is_research_path(source_path: Path, config: SecondBrainConfig) -> bool:
    if "research" in {part.lower() for part in source_path.parts}:
        return True
    if is_relative_to(source_path, config.raw_dir):
        relative = source_path.resolve().relative_to(config.raw_dir.resolve())
        return "research" in {part.lower() for part in relative.parts}
    return False


def _is_research_candidate(source_path: Path, source_text: str, config: SecondBrainConfig, *, forced: bool) -> bool:
    if forced:
        return True
    if _is_research_path(source_path, config):
        return True
    return len(source_text) >= config.research_size_threshold


def _split_fixed_windows(text: str, *, max_chars: int) -> list[str]:
    chunks: list[str] = []
    overlap = max(300, max_chars // 10)
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = max(0, end - overlap)
    return chunks


def _split_text_into_chunks(text: str, *, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    parts = re.split(r"(?m)(?=^#{1,6}\s+)", text)
    if len(parts) <= 1:
        return _split_fixed_windows(text, max_chars=max_chars)

    chunks: list[str] = []
    current = ""
    for part in parts:
        piece = part.strip()
        if not piece:
            continue
        if len(piece) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_fixed_windows(piece, max_chars=max_chars))
            continue
        candidate = f"{current}\n\n{piece}".strip() if current else piece
        if len(candidate) > max_chars and current:
            chunks.append(current)
            current = piece
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or _split_fixed_windows(text, max_chars=max_chars)


def _normalize_note_payload(payload: dict[str, Any], fallback_title: str) -> dict[str, Any]:
    title = str(payload.get("title", fallback_title)).strip() or fallback_title
    slug = slugify(str(payload.get("slug", "")) or title)
    folder = str(payload.get("folder", "wiki")).strip() or "wiki"
    tags = payload.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    clean_tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    body = str(payload.get("body_markdown", "")).strip() or "No summary was generated."
    related = payload.get("related_slugs", [])
    if not isinstance(related, list):
        related = []
    clean_related = [str(item).strip() for item in related if str(item).strip()]
    return {
        "title": title,
        "slug": slug,
        "folder": folder,
        "tags": clean_tags,
        "body_markdown": body,
        "related_slugs": clean_related,
    }


def _dedupe_notes(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for note in notes:
        slug = slugify(str(note.get("slug", "")) or str(note.get("title", "")))
        if slug in seen:
            continue
        seen.add(slug)
        deduped.append(note)
    return deduped


def _merge_chunk_notes_with_llm(
    chunk_notes: list[dict[str, Any]],
    source_path: Path,
    config: SecondBrainConfig,
    *,
    context_block: str,
    research_mode: bool,
) -> list[dict[str, Any]]:
    if len(chunk_notes) <= 1:
        return chunk_notes

    model = config.research_model if research_mode else config.ollama_model
    merge_prompt = (
        "Merge chunk-level drafts into final atomic notes.\n"
        "Return strict JSON object with key 'notes'.\n"
        "notes must be an array of objects with keys: title, slug, folder, tags, body_markdown, related_slugs.\n"
        "Prefer 1-4 notes total, deduplicated and coherent.\n"
        f"Source path: {source_path}\n\n"
        "System context:\n"
        f"{context_block}\n\n"
        "Chunk drafts JSON:\n"
        f"{json.dumps(chunk_notes, ensure_ascii=False)}"
    )
    merge_system_prompt = (
        "You are a strict JSON merger for wiki notes. "
        "Output only one JSON object and no extra text."
    )
    output = chat_text(
        provider=os.getenv("LLM_PROVIDER", "ollama"),
        model=model,
        system_prompt=merge_system_prompt,
        user_prompt=merge_prompt,
        temperature=config.temperature,
        ollama_host=config.ollama_host,
        ollama_options=dict(config.ollama_options),
    )
    parsed = extract_json_object(output)
    notes = parsed.get("notes")
    if not isinstance(notes, list):
        return chunk_notes
    normalized = [
        _normalize_note_payload(item, fallback_title=f"{source_path.stem}-note-{index + 1}")
        for index, item in enumerate(notes)
        if isinstance(item, dict)
    ]
    return _dedupe_notes(normalized) or chunk_notes


def _move_processed(source_path: Path, config: SecondBrainConfig) -> None:
    if config.move_only_if_under_raw and not is_relative_to(source_path, config.raw_dir):
        return
    config.processed_dir.mkdir(parents=True, exist_ok=True)
    target = config.processed_dir / source_path.name
    if target.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = config.processed_dir / f"{source_path.stem}-{stamp}{source_path.suffix}"
    shutil.move(str(source_path), str(target))


def process_file(
    source_path: Path,
    config: SecondBrainConfig | None = None,
    *,
    force_research: bool = False,
) -> list[Path]:
    cfg = config or load_config()
    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path}")

    text = _read_source_text(source_path)
    is_research = _is_research_candidate(source_path, text, cfg, forced=force_research)
    model = cfg.research_model if is_research else cfg.ollama_model
    max_chars = cfg.research_max_chars_per_call if is_research else cfg.max_chars_per_call
    source_hint = f"{source_path.name}\n{text[:2500]}"
    context_block = _render_context(cfg, source_hint=source_hint)
    system_prompt = _read_rules(cfg)
    chunks = _split_text_into_chunks(text, max_chars=max_chars)
    chunk_notes: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks, start=1):
        user_prompt = _render_prompt(
            source_path,
            chunk,
            cfg,
            context_block=context_block,
            chunk_index=index if len(chunks) > 1 else None,
            total_chunks=len(chunks) if len(chunks) > 1 else None,
            research_mode=is_research,
        )
        model_output = chat_text(
            provider=os.getenv("LLM_PROVIDER", "ollama"),
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=cfg.temperature,
            ollama_host=cfg.ollama_host,
            ollama_options=dict(cfg.ollama_options),
        )
        parsed = extract_json_object(model_output)
        if isinstance(parsed.get("notes"), list):
            for item in parsed["notes"]:
                if isinstance(item, dict):
                    chunk_notes.append(_normalize_note_payload(item, fallback_title=f"{source_path.stem}-note-{index}"))
        else:
            chunk_notes.append(_normalize_note_payload(parsed, fallback_title=f"{source_path.stem}-note-{index}"))

    merged_notes = _merge_chunk_notes_with_llm(
        chunk_notes,
        source_path,
        cfg,
        context_block=context_block,
        research_mode=is_research,
    )
    forced_folder = "research" if is_research else None
    note_paths: list[Path] = []
    for payload in merged_notes:
        note_paths.append(_write_note(payload, source_path, cfg, forced_folder=forced_folder))
    _move_processed(source_path, cfg)
    LOGGER.info("Processed %s -> %s notes=%s model=%s", source_path, forced_folder or "wiki", len(note_paths), model)
    return note_paths


def run_ingest(
    file_path: Path | None = None,
    config: SecondBrainConfig | None = None,
    *,
    research_only: bool = False,
) -> int:
    cfg = config or load_config()
    for required in (
        cfg.raw_dir,
        cfg.processed_dir,
        cfg.incoming_dir,
        cfg.incoming_processed_dir,
        cfg.wiki_root,
        cfg.mocs_dir,
        cfg.projects_dir,
        cfg.wiki_system_dir,
        cfg.research_dir,
    ):
        required.mkdir(parents=True, exist_ok=True)

    if file_path is not None:
        process_file(file_path, cfg, force_research=research_only)
        return 1

    research_root = cfg.raw_dir / "research"
    processed_count = 0
    for candidate in cfg.raw_dir.rglob("*"):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in cfg.file_extensions:
            continue
        if candidate.suffix.lower() == ".jsonl":
            continue
        if is_relative_to(candidate, cfg.processed_dir):
            continue
        if is_relative_to(candidate, cfg.incoming_dir):
            continue
        if is_relative_to(candidate, cfg.raw_dir / "system-scan"):
            continue
        if research_only and not is_relative_to(candidate, research_root):
            continue
        if not research_only and is_relative_to(candidate, research_root):
            continue
        try:
            process_file(candidate, cfg, force_research=research_only)
            processed_count += 1
        except Exception as exc:
            LOGGER.exception("Failed to process %s: %s", candidate, exc)
    return processed_count

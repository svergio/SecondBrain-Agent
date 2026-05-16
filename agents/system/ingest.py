from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import frontmatter

from agents.system.config import SystemConfig, load_config
from shared.file_walk import FileWalkEntry, iter_file_entries, iter_files
from shared.llm_backend import chat_text
from shared.llm_json import extract_json_object
from shared.paths import slugify
from shared.rag_context import retrieve_vault_context_block


LOGGER = logging.getLogger(__name__)
KEY_FILES = ("README.md", "pyproject.toml", "package.json", "docker-compose.yml", "docker-compose.yaml")
CHECKPOINT_FILE = "scan-checkpoint.json"
SUMMARY_FILE = "scan-summary.json"


def _find_project_root(path: Path, root: Path) -> Path:
    current = path.parent
    while True:
        if (current / ".git").exists():
            return current
        if current == root:
            parts = path.relative_to(root).parts
            if not parts:
                return root
            return root / parts[0]
        current = current.parent


def _read_rules(config: SystemConfig) -> str:
    if not config.rules_path.exists():
        raise FileNotFoundError(f"Rules file not found: {config.rules_path}")
    return config.rules_path.read_text(encoding="utf-8")


def _truncate_text(value: str, limit: int = 1_200) -> str:
    clean = value.strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit] + "\n...[truncated]"


def _to_iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _checkpoint_path(config: SystemConfig) -> Path:
    return config.raw_output_dir / CHECKPOINT_FILE


def _summary_path(config: SystemConfig) -> Path:
    return config.raw_output_dir / SUMMARY_FILE


def _write_checkpoint(config: SystemConfig, state: dict[str, Any]) -> None:
    config.raw_output_dir.mkdir(parents=True, exist_ok=True)
    _checkpoint_path(config).write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _read_checkpoint(config: SystemConfig) -> dict[str, Any]:
    path = _checkpoint_path(config)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        LOGGER.warning("Failed to parse checkpoint file: %s", path)
    return {}


def _write_json_summary(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _safe_read_text(path: Path, *, limit: int = 2_000) -> str:
    try:
        return _truncate_text(path.read_text(encoding="utf-8", errors="replace"), limit=limit)
    except OSError:
        return ""


LOWER_KEY_FILES = {item.lower() for item in KEY_FILES}


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for row in records:
            handle.write(json.dumps(row, ensure_ascii=False))
            handle.write("\n")


def _inventory_file_name(started_at: datetime, index: int) -> str:
    stamp = started_at.strftime("%Y%m%d-%H%M")
    return f"inventory-{stamp}-part{index:02d}.jsonl"


def _record_from_entry(root: Path, entry: FileWalkEntry) -> dict[str, Any]:
    directory = str((root / entry.relative_path).parent)
    return {
        "root": str(root),
        "path": str(entry.path),
        "relative_path": str(entry.relative_path),
        "directory": directory,
        "extension": entry.path.suffix.lower(),
        "size_bytes": entry.size_bytes,
        "depth": entry.depth,
        "mtime": _to_iso_from_epoch(entry.mtime_epoch),
        "key_file": entry.path.name.lower() in LOWER_KEY_FILES,
    }


def _empty_dir_stat() -> dict[str, Any]:
    return {
        "files_count": 0,
        "total_bytes": 0,
        "extensions": Counter(),
        "key_files": [],
        "sample_files": [],
        "latest_mtime_epoch": 0.0,
    }


def _update_dir_stat(stats: dict[str, dict[str, Any]], root: Path, entry: FileWalkEntry) -> None:
    directory = str((root / entry.relative_path).parent)
    stat = stats.get(directory)
    if stat is None:
        stat = _empty_dir_stat()
        stats[directory] = stat
    stat["files_count"] += 1
    stat["total_bytes"] += entry.size_bytes
    stat["extensions"][entry.path.suffix.lower() or "<none>"] += 1
    if entry.path.name.lower() in LOWER_KEY_FILES and len(stat["key_files"]) < 4:
        stat["key_files"].append(str(entry.path))
    if len(stat["sample_files"]) < 8:
        stat["sample_files"].append(str(entry.path))
    stat["latest_mtime_epoch"] = max(float(stat["latest_mtime_epoch"]), entry.mtime_epoch)


def _serialize_dir_stat(directory: str, stat: dict[str, Any]) -> dict[str, Any]:
    extensions = stat["extensions"].most_common(10)
    return {
        "directory": directory,
        "files_count": int(stat["files_count"]),
        "total_bytes": int(stat["total_bytes"]),
        "extensions_top": [{"ext": ext, "count": count} for ext, count in extensions],
        "key_files": list(stat["key_files"]),
        "sample_files": list(stat["sample_files"]),
        "latest_mtime": _to_iso_from_epoch(float(stat["latest_mtime_epoch"])) if stat["latest_mtime_epoch"] else "",
    }


def _build_batch_summary(batch: list[dict[str, Any]]) -> str:
    lines = []
    for item in batch:
        lines.append(
            (
                f"- Directory: {item['directory']}\n"
                f"  Files: {item['files_count']}, Bytes: {item['total_bytes']}, Latest: {item['latest_mtime']}\n"
                f"  Top extensions: {item['extensions_top']}\n"
                f"  Key files: {item['key_files']}\n"
                f"  Sample files: {item['sample_files']}"
            )
        )
    return "\n".join(lines)


def _collect_project_files(config: SystemConfig) -> dict[Path, list[Path]]:
    grouped: dict[Path, list[Path]] = defaultdict(list)
    for root in config.scan_roots:
        for candidate in iter_files(
            root=root,
            include_suffixes=set(config.interesting_extensions),
            exclude_dir_names=config.exclude_dir_names,
            exclude_globs=list(config.exclude_globs),
            max_file_size_bytes=config.max_file_size_bytes,
            max_depth=config.max_depth,
            follow_symlinks=config.follow_symlinks,
        ):
            project_root = _find_project_root(candidate, root)
            files = grouped[project_root]
            if len(files) < config.max_files_per_project:
                files.append(candidate)
    return grouped


def _append_rag_context(prompt: str, query: str, config: SystemConfig) -> str:
    block = retrieve_vault_context_block(query, options=config.rag_context)
    if block:
        return prompt + "\n\n" + block
    return prompt


def _build_project_prompt(project_root: Path, summary: str, config: SystemConfig) -> str:
    prompt = (
        "Create a technical knowledge note from the local project summary.\n"
        "Return strict JSON with keys: title, slug, folder, tags, body_markdown, related_paths.\n"
        "Use folder value from: System, Research.\n"
        f"Analyzed project root: {project_root}\n\n"
        "Local summary:\n"
        f"{summary}"
    )
    return _append_rag_context(prompt, f"project {project_root.name} {summary[:1500]}", config)


def _build_local_summary(project_root: Path, files: list[Path]) -> str:
    sample = sorted(files)[:20]
    key_files_data: list[str] = []
    for name in KEY_FILES:
        match = next((item for item in files if item.name.lower() == name.lower()), None)
        if match and match.exists():
            key_files_data.append(f"## {match}\n{_safe_read_text(match)}")

    file_listing = "\n".join(f"- {item}" for item in sample)
    key_files_block = "\n\n".join(key_files_data) if key_files_data else "No key manifests found."
    return (
        f"Project root: {project_root}\n"
        f"Total sampled files: {len(files)}\n"
        "Sample file list:\n"
        f"{file_listing}\n\n"
        "Key file excerpts:\n"
        f"{key_files_block}"
    )


def _build_deep_prompt(
    batch: list[dict[str, Any]],
    raw_inventory_paths: list[str],
    checkpoint_path: Path,
    config: SystemConfig,
) -> str:
    summary = _build_batch_summary(batch)
    prompt = (
        "Create one technical knowledge note from deep filesystem inventory.\n"
        "Return strict JSON with keys: title, slug, folder, tags, body_markdown, related_paths.\n"
        "Focus on architectural findings, risks, and actionable maintenance insights.\n"
        "Use folder value from: System, Research.\n"
        "Mention that full evidence is stored in raw inventory shards.\n\n"
        f"Checkpoint file: {checkpoint_path}\n"
        f"Raw inventory shards: {raw_inventory_paths}\n\n"
        "Directory batch summary:\n"
        f"{summary}"
    )
    return _append_rag_context(prompt, f"filesystem inventory {summary[:1500]}", config)


def _target_dir(config: SystemConfig, folder: str) -> Path:
    return config.output_research_dir if folder.strip().lower() == "research" else config.output_system_dir


def _write_note(config: SystemConfig, parsed: dict[str, Any], project_root: Path) -> Path:
    title = str(parsed.get("title", f"System note {project_root.name}")).strip()
    slug = slugify(str(parsed.get("slug", "")) or title)
    folder = str(parsed.get("folder", "System"))
    tags = parsed.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    body = str(parsed.get("body_markdown", "")).strip() or "No content generated."
    related_paths = parsed.get("related_paths", [])
    if not isinstance(related_paths, list):
        related_paths = []

    target_dir = _target_dir(config, folder)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{slug}.md"
    if target.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = target_dir / f"{slug}-{stamp}.md"

    metadata = {
        "title": title,
        "tags": tags,
        "source_project": str(project_root),
        "related_paths": [str(item) for item in related_paths],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    post = frontmatter.Post(body, **metadata)
    target.write_text(frontmatter.dumps(post), encoding="utf-8")
    return target


def _run_project_scan(config: SystemConfig) -> dict[str, Any]:
    grouped = _collect_project_files(config)
    project_roots = sorted(grouped.keys())[: config.max_projects_per_run]
    if not project_roots:
        LOGGER.info("No files matched scan criteria.")
        return {
            "notes_written": 0,
            "mode": "project",
            "projects_seen": 0,
            "errors": 0,
        }

    rules = _read_rules(config)
    written = 0
    errors = 0
    for project_root in project_roots:
        summary = _build_local_summary(project_root, grouped.get(project_root, []))
        try:
            output = chat_text(
                provider=os.getenv("LLM_PROVIDER", "ollama"),
                model=config.ollama_model,
                system_prompt=rules,
                user_prompt=_build_project_prompt(project_root, summary, config),
                temperature=config.temperature,
                ollama_host=config.ollama_host,
            )
            parsed = extract_json_object(output)
            note_path = _write_note(config, parsed, project_root)
            written += 1
            LOGGER.info("System note created: %s", note_path)
        except Exception as exc:
            errors += 1
            LOGGER.exception("Failed to analyze project %s: %s", project_root, exc)
    return {
        "notes_written": written,
        "mode": "project",
        "projects_seen": len(project_roots),
        "errors": errors,
    }


def _run_exhaustive_scan(config: SystemConfig) -> dict[str, Any]:
    config.raw_output_dir.mkdir(parents=True, exist_ok=True)
    rules = _read_rules(config)
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    deadline = started_monotonic + float(config.max_runtime_minutes * 60)
    checkpoint = _read_checkpoint(config)
    dir_stats: dict[str, dict[str, Any]] = {}
    inventory_buffer: list[dict[str, Any]] = []
    shard_paths: list[str] = []
    checkpoint_counter = 0
    shard_index = int(checkpoint.get("last_shard_index", 0))
    files_scanned = 0
    bytes_scanned = 0
    notes_written = 0
    llm_errors = 0
    read_errors = 0
    stopped_by_limits = False

    for root in config.scan_roots:
        for entry in iter_file_entries(
            root=root,
            include_suffixes=set(config.interesting_extensions),
            exclude_dir_names=config.exclude_dir_names,
            exclude_globs=list(config.exclude_globs),
            max_file_size_bytes=config.max_file_size_bytes,
            max_depth=config.max_depth,
            follow_symlinks=config.follow_symlinks,
        ):
            now = time.monotonic()
            if now > deadline:
                stopped_by_limits = True
                break
            if files_scanned >= config.max_files_total or bytes_scanned >= config.max_bytes_total:
                stopped_by_limits = True
                break

            try:
                row = _record_from_entry(root, entry)
                inventory_buffer.append(row)
                _update_dir_stat(dir_stats, root, entry)
                files_scanned += 1
                bytes_scanned += entry.size_bytes
            except Exception:
                read_errors += 1
                continue

            if len(inventory_buffer) >= config.inventory_shard_size:
                shard_index += 1
                shard_path = config.raw_output_dir / _inventory_file_name(started_at, shard_index)
                _append_jsonl(shard_path, inventory_buffer)
                shard_paths.append(str(shard_path))
                inventory_buffer = []

            checkpoint_counter += 1
            if checkpoint_counter >= config.checkpoint_every_n_files:
                checkpoint_counter = 0
                _write_checkpoint(
                    config,
                    {
                        "mode": "exhaustive",
                        "started_at": started_at.isoformat(),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "files_scanned": files_scanned,
                        "bytes_scanned": bytes_scanned,
                        "last_shard_index": shard_index,
                        "notes_written": notes_written,
                        "scan_roots": [str(item) for item in config.scan_roots],
                    },
                )
        if stopped_by_limits:
            break

    if inventory_buffer:
        shard_index += 1
        shard_path = config.raw_output_dir / _inventory_file_name(started_at, shard_index)
        _append_jsonl(shard_path, inventory_buffer)
        shard_paths.append(str(shard_path))

    serialized_dirs = [
        _serialize_dir_stat(directory, stat)
        for directory, stat in sorted(dir_stats.items(), key=lambda item: item[1]["files_count"], reverse=True)
    ]
    batch_size = max(1, config.summarize_every_n_dirs)
    for start in range(0, len(serialized_dirs), batch_size):
        batch = serialized_dirs[start : start + batch_size]
        if not batch:
            continue
        anchor_dir = Path(batch[0]["directory"])
        try:
            output = chat_text(
                provider=os.getenv("LLM_PROVIDER", "ollama"),
                model=config.ollama_model,
                system_prompt=rules,
                user_prompt=_build_deep_prompt(
                    batch, shard_paths[-6:], _checkpoint_path(config), config
                ),
                temperature=config.temperature,
                ollama_host=config.ollama_host,
            )
            parsed = extract_json_object(output)
            note_path = _write_note(config, parsed, anchor_dir)
            notes_written += 1
            LOGGER.info("System deep note created: %s", note_path)
        except Exception as exc:
            llm_errors += 1
            LOGGER.exception("Failed to summarize directory batch (size=%s): %s", len(batch), exc)

    finished_at = datetime.now(timezone.utc)
    summary = {
        "mode": "exhaustive",
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_seconds": int(time.monotonic() - started_monotonic),
        "scan_roots": [str(item) for item in config.scan_roots],
        "files_scanned": files_scanned,
        "bytes_scanned": bytes_scanned,
        "directories_scanned": len(serialized_dirs),
        "notes_written": notes_written,
        "llm_errors": llm_errors,
        "read_errors": read_errors,
        "stopped_by_limits": stopped_by_limits,
        "inventory_shards": shard_paths,
    }
    _write_json_summary(_summary_path(config), summary)
    _write_checkpoint(
        config,
        {
            "mode": "exhaustive",
            "started_at": started_at.isoformat(),
            "updated_at": finished_at.isoformat(),
            "files_scanned": files_scanned,
            "bytes_scanned": bytes_scanned,
            "last_shard_index": shard_index,
            "notes_written": notes_written,
            "completed": True,
            "summary_path": str(_summary_path(config)),
            "scan_roots": [str(item) for item in config.scan_roots],
        },
    )
    return summary


def run_scan(config: SystemConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    cfg.output_system_dir.mkdir(parents=True, exist_ok=True)
    cfg.output_research_dir.mkdir(parents=True, exist_ok=True)
    if cfg.crawl_mode == "exhaustive":
        return _run_exhaustive_scan(cfg)
    return _run_project_scan(cfg)

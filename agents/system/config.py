from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.rag_context import RagContextOptions, load_rag_context_options
from shared.vault_paths import VaultPaths
from shared.workspace import build_vault_paths, rules_path, scan_roots as default_scan_roots


@dataclass(frozen=True)
class SystemConfig:
    scan_roots: tuple[Path, ...]
    rules_path: Path
    output_system_dir: Path
    output_research_dir: Path
    raw_output_dir: Path
    ollama_model: str
    ollama_host: str
    temperature: float
    crawl_mode: str
    max_file_size_bytes: int
    max_depth: int
    max_files_per_project: int
    max_projects_per_run: int
    max_runtime_minutes: int
    max_files_total: int
    max_bytes_total: int
    checkpoint_every_n_files: int
    inventory_shard_size: int
    summarize_every_n_dirs: int
    follow_symlinks: bool
    interesting_extensions: tuple[str, ...]
    exclude_dir_names: set[str]
    exclude_globs: tuple[str, ...]
    rag_context: RagContextOptions


def _as_path(value: str | Path) -> Path:
    return Path(value)


def _as_int(value: Any, default: int, *, minimum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def load_config(config_path: Path | None = None) -> SystemConfig:
    defaults = build_vault_paths()
    config_file = config_path or Path(__file__).resolve().parent / "config.yaml"
    raw_data: dict[str, Any] = {}
    if config_file.exists():
        parsed = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        if isinstance(parsed, dict):
            raw_data = parsed

    scan_roots = tuple(
        _as_path(item) for item in raw_data.get("scan_roots", list(default_scan_roots()))
    )
    crawl_mode = str(raw_data.get("crawl_mode", "project")).strip().lower()
    if crawl_mode not in {"project", "exhaustive"}:
        crawl_mode = "project"

    return SystemConfig(
        scan_roots=scan_roots,
        rules_path=_as_path(raw_data.get("rules_path", rules_path("AGENT_RULES_System.md"))),
        output_system_dir=_as_path(raw_data.get("output_system_dir", defaults.wiki_system_dir)),
        output_research_dir=_as_path(raw_data.get("output_research_dir", defaults.research_dir)),
        raw_output_dir=_as_path(raw_data.get("raw_output_dir", defaults.raw_dir / "system-scan")),
        ollama_model=str(raw_data.get("ollama_model", "deepseek-r1:14b")),
        ollama_host=str(raw_data.get("ollama_host", "http://localhost:11434")),
        temperature=float(raw_data.get("temperature", 0.05)),
        crawl_mode=crawl_mode,
        max_file_size_bytes=_as_int(raw_data.get("max_file_size_bytes"), 300_000, minimum=1_000),
        max_depth=_as_int(raw_data.get("max_depth"), 7, minimum=1),
        max_files_per_project=_as_int(raw_data.get("max_files_per_project"), 80, minimum=1),
        max_projects_per_run=_as_int(raw_data.get("max_projects_per_run"), 40, minimum=1),
        max_runtime_minutes=_as_int(raw_data.get("max_runtime_minutes"), 240, minimum=1),
        max_files_total=_as_int(raw_data.get("max_files_total"), 150_000, minimum=100),
        max_bytes_total=_as_int(raw_data.get("max_bytes_total"), 2_000_000_000, minimum=1_000_000),
        checkpoint_every_n_files=_as_int(raw_data.get("checkpoint_every_n_files"), 500, minimum=10),
        inventory_shard_size=_as_int(raw_data.get("inventory_shard_size"), 2_000, minimum=100),
        summarize_every_n_dirs=_as_int(raw_data.get("summarize_every_n_dirs"), 8, minimum=1),
        follow_symlinks=_as_bool(raw_data.get("follow_symlinks"), False),
        interesting_extensions=tuple(
            str(item).lower()
            for item in raw_data.get(
                "interesting_extensions",
                [".py", ".md", ".json", ".yml", ".yaml", ".toml", ".ts", ".tsx", ".js", ".ps1"],
            )
        ),
        exclude_dir_names=set(raw_data.get("exclude_dir_names", [])),
        exclude_globs=tuple(str(item) for item in raw_data.get("exclude_globs", [])),
        rag_context=load_rag_context_options(raw_data),
    )

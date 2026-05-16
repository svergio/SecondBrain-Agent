from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.rag_context import RagContextOptions, load_rag_context_options
from shared.vault_paths import VaultPaths
from shared.workspace import build_vault_paths, rules_path


@dataclass(frozen=True)
class SecondBrainConfig:
    raw_dir: Path
    processed_dir: Path
    incoming_dir: Path
    incoming_processed_dir: Path
    wiki_root: Path
    mocs_dir: Path
    projects_dir: Path
    wiki_system_dir: Path
    research_dir: Path
    system_scan_summary_path: Path
    rules_path: Path
    ollama_model: str
    research_model: str
    ollama_host: str
    temperature: float
    ollama_options: tuple[tuple[str, Any], ...]
    max_chars_per_call: int
    research_max_chars_per_call: int
    research_size_threshold: int
    context_note_limit: int
    move_only_if_under_raw: bool
    file_extensions: tuple[str, ...]
    rag_context: RagContextOptions


def _as_path(value: str | Path) -> Path:
    return Path(value)


def load_config(config_path: Path | None = None) -> SecondBrainConfig:
    defaults = build_vault_paths()
    config_file = config_path or Path(__file__).resolve().parent / "config.yaml"
    raw_data: dict[str, Any] = {}
    if config_file.exists():
        parsed = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        if isinstance(parsed, dict):
            raw_data = parsed

    extensions = tuple(raw_data.get("file_extensions", [".md", ".txt", ".json"]))

    opts_raw = raw_data.get("ollama_options")
    if isinstance(opts_raw, dict):
        ollama_options = tuple((str(k), opts_raw[k]) for k in opts_raw)
    else:
        ollama_options = ()

    return SecondBrainConfig(
        raw_dir=_as_path(raw_data.get("raw_dir", defaults.raw_dir)),
        processed_dir=_as_path(raw_data.get("processed_dir", defaults.processed_dir)),
        incoming_dir=_as_path(raw_data.get("incoming_dir", defaults.incoming_dir)),
        incoming_processed_dir=_as_path(
            raw_data.get("incoming_processed_dir", defaults.incoming_processed_dir)
        ),
        wiki_root=_as_path(raw_data.get("wiki_root", defaults.wiki_root)),
        mocs_dir=_as_path(raw_data.get("mocs_dir", defaults.mocs_dir)),
        projects_dir=_as_path(raw_data.get("projects_dir", defaults.projects_dir)),
        wiki_system_dir=_as_path(raw_data.get("wiki_system_dir", defaults.wiki_system_dir)),
        research_dir=_as_path(raw_data.get("research_dir", defaults.research_dir)),
        system_scan_summary_path=_as_path(
            raw_data.get("system_scan_summary_path", defaults.raw_dir / "system-scan" / "scan-summary.json")
        ),
        rules_path=_as_path(raw_data.get("rules_path", rules_path("AGENT_RULES_SecondBrain.md"))),
        ollama_model=str(
            os.getenv("SECOND_BRAIN_OLLAMA_MODEL", raw_data.get("ollama_model", "deepseek-r1:14b"))
        ),
        research_model=str(
            os.getenv("SECOND_BRAIN_RESEARCH_MODEL", raw_data.get("research_model", "deepseek-r1:70b"))
        ),
        ollama_host=str(os.getenv("OLLAMA_HOST", raw_data.get("ollama_host", "http://localhost:11434"))),
        temperature=float(raw_data.get("temperature", 0.1)),
        ollama_options=ollama_options,
        max_chars_per_call=int(
            os.getenv("SECOND_BRAIN_MAX_CHARS_PER_CALL", raw_data.get("max_chars_per_call", 24_000))
        ),
        research_max_chars_per_call=int(
            os.getenv("SECOND_BRAIN_RESEARCH_MAX_CHARS", raw_data.get("research_max_chars_per_call", 60_000))
        ),
        research_size_threshold=int(
            os.getenv("SECOND_BRAIN_RESEARCH_SIZE_THRESHOLD", raw_data.get("research_size_threshold", 50_000))
        ),
        context_note_limit=max(1, int(raw_data.get("context_note_limit", 4))),
        move_only_if_under_raw=bool(raw_data.get("move_only_if_under_raw", True)),
        file_extensions=tuple(str(item).lower() for item in extensions),
        rag_context=load_rag_context_options(raw_data),
    )

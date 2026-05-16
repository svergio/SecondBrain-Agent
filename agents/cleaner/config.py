from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.rag_context import RagContextOptions, load_rag_context_options
from shared.vault_paths import VaultPaths
from shared.workspace import agent_log_dir, build_vault_paths, rules_path


@dataclass(frozen=True)
class CleanerConfig:
    raw_dir: Path
    jury_reports_dir: Path
    archive_root: Path
    allowed_roots: tuple[Path, ...]
    blocked_roots: tuple[Path, ...]
    log_dir: Path
    rules_path: Path
    ollama_model: str
    ollama_host: str
    llm_provider: str
    temperature: float
    max_actions_per_llm_batch: int
    max_note_body_chars: int
    use_llm: bool
    passthrough_without_llm: bool
    rag_context: RagContextOptions


def _as_path(value: str | Path) -> Path:
    return Path(value)


def load_config(config_path: Path | None = None) -> CleanerConfig:
    defaults = build_vault_paths()
    config_file = config_path or Path(__file__).resolve().parent / "config.yaml"
    raw_data: dict[str, Any] = {}
    if config_file.exists():
        parsed = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        if isinstance(parsed, dict):
            raw_data = parsed

    default_allowed = (
        defaults.wiki_root,
        defaults.mocs_dir,
        defaults.projects_dir,
        defaults.wiki_system_dir,
        defaults.research_dir,
    )
    default_blocked = (
        defaults.incoming_dir,
        defaults.incoming_processed_dir,
        defaults.processed_dir,
        defaults.rag_dir,
    )
    return CleanerConfig(
        raw_dir=_as_path(raw_data.get("raw_dir", defaults.raw_dir)),
        jury_reports_dir=_as_path(
            raw_data.get("jury_reports_dir", defaults.wiki_system_dir / "JuryReports")
        ),
        archive_root=_as_path(raw_data.get("archive_root", defaults.wiki_root / "Archive")),
        allowed_roots=tuple(_as_path(item) for item in raw_data.get("allowed_roots", default_allowed)),
        blocked_roots=tuple(_as_path(item) for item in raw_data.get("blocked_roots", default_blocked)),
        log_dir=_as_path(raw_data.get("log_dir", agent_log_dir())),
        rules_path=_as_path(raw_data.get("rules_path", rules_path("AGENT_RULES_Cleaner.md"))),
        ollama_model=str(os.getenv("CLEANER_OLLAMA_MODEL", raw_data.get("ollama_model", "deepseek-r1:14b"))),
        ollama_host=str(os.getenv("OLLAMA_HOST", raw_data.get("ollama_host", "http://localhost:11434"))),
        llm_provider=str(os.getenv("LLM_PROVIDER", raw_data.get("llm_provider", "ollama"))),
        temperature=float(raw_data.get("temperature", 0.05)),
        max_actions_per_llm_batch=int(raw_data.get("max_actions_per_llm_batch", 6)),
        max_note_body_chars=int(raw_data.get("max_note_body_chars", 8000)),
        use_llm=bool(raw_data.get("use_llm", True)),
        passthrough_without_llm=bool(raw_data.get("passthrough_without_llm", True)),
        rag_context=load_rag_context_options(raw_data),
    )

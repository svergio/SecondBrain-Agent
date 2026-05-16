from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.rag_context import RagContextOptions, load_rag_context_options
from shared.vault_paths import VaultPaths
from shared.workspace import build_vault_paths, rules_path


@dataclass(frozen=True)
class WikiEngineerConfig:
    vault_dirs: tuple[Path, ...]
    mocs_dir: Path
    review_dir: Path
    rules_path: Path
    ollama_model: str
    ollama_host: str
    temperature: float
    max_notes_per_run: int
    max_note_chars: int
    large_note_chars: int
    max_links_per_note: int
    dry_run: bool
    rag_context: RagContextOptions


def _as_path(value: str | Path) -> Path:
    return Path(value)


def load_config(config_path: Path | None = None) -> WikiEngineerConfig:
    defaults = build_vault_paths()
    config_file = config_path or Path(__file__).resolve().parent / "config.yaml"
    raw_data: dict[str, Any] = {}
    if config_file.exists():
        parsed = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        if isinstance(parsed, dict):
            raw_data = parsed

    default_dirs = (
        defaults.wiki_root,
        defaults.mocs_dir,
        defaults.projects_dir,
        defaults.wiki_system_dir,
        defaults.research_dir,
    )

    return WikiEngineerConfig(
        vault_dirs=tuple(_as_path(item) for item in raw_data.get("vault_dirs", default_dirs)),
        mocs_dir=_as_path(raw_data.get("mocs_dir", defaults.mocs_dir)),
        review_dir=_as_path(
            raw_data.get("review_dir", defaults.wiki_system_dir / "WikiEngineerReviews")
        ),
        rules_path=_as_path(raw_data.get("rules_path", rules_path("AGENT_RULES_WikiEngineer.md"))),
        ollama_model=str(raw_data.get("ollama_model", "deepseek-r1:14b")),
        ollama_host=str(raw_data.get("ollama_host", "http://localhost:11434")),
        temperature=float(raw_data.get("temperature", 0.1)),
        max_notes_per_run=int(raw_data.get("max_notes_per_run", 80)),
        max_note_chars=int(raw_data.get("max_note_chars", 16_000)),
        large_note_chars=int(raw_data.get("large_note_chars", 8_000)),
        max_links_per_note=int(raw_data.get("max_links_per_note", 6)),
        dry_run=bool(raw_data.get("dry_run", False)),
        rag_context=load_rag_context_options(raw_data),
    )

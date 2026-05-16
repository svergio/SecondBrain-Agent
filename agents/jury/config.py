from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.rag_context import RagContextOptions, load_rag_context_options
from shared.vault_paths import VaultPaths
from shared.workspace import build_vault_paths, rules_path


DEFAULT_RAG_PROBE_QUERIES = (
    "orphan note without wikilinks empty fragment placeholder",
    "outdated obsolete stale superseded no longer relevant",
    "duplicate overlapping topic redundant copy",
    "not atomic multiple unrelated ideas in one note",
    "low quality draft todo unfinished vague content",
)


@dataclass(frozen=True)
class JuryConfig:
    vault_dirs: tuple[Path, ...]
    output_dir: Path
    rules_path: Path
    ollama_model: str
    ollama_host: str
    llm_provider: str
    temperature: float
    stale_days: int
    orphan_threshold: float
    max_actions_per_run: int
    max_candidates_per_run: int
    max_notes_per_llm_batch: int
    max_note_body_chars: int
    use_llm: bool
    fallback_to_heuristics: bool
    rag_enabled: bool
    rag_config_path: Path | None
    rag_probe_queries: tuple[str, ...]
    rag_top_k_per_query: int
    rag_probe_distance_max: float
    rag_index_full_pass: bool
    rag_full_pass_max_notes: int
    rag_context: RagContextOptions


def _as_path(value: str | Path) -> Path:
    return Path(value)


def load_config(config_path: Path | None = None) -> JuryConfig:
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

    rag_path_raw = raw_data.get("rag_config_path")
    rag_config_path = _as_path(rag_path_raw) if rag_path_raw else None

    probe_queries = raw_data.get("rag_probe_queries", list(DEFAULT_RAG_PROBE_QUERIES))
    if not isinstance(probe_queries, list):
        probe_queries = list(DEFAULT_RAG_PROBE_QUERIES)

    return JuryConfig(
        vault_dirs=tuple(_as_path(item) for item in raw_data.get("vault_dirs", default_dirs)),
        output_dir=_as_path(raw_data.get("output_dir", defaults.wiki_system_dir / "JuryReports")),
        rules_path=_as_path(raw_data.get("rules_path", rules_path("AGENT_RULES_Jury.md"))),
        ollama_model=str(os.getenv("JURY_OLLAMA_MODEL", raw_data.get("ollama_model", "deepseek-r1:14b"))),
        ollama_host=str(os.getenv("OLLAMA_HOST", raw_data.get("ollama_host", "http://localhost:11434"))),
        llm_provider=str(os.getenv("LLM_PROVIDER", raw_data.get("llm_provider", "ollama"))),
        temperature=float(raw_data.get("temperature", 0.1)),
        stale_days=int(raw_data.get("stale_days", 180)),
        orphan_threshold=float(raw_data.get("orphan_threshold", 0.8)),
        max_actions_per_run=int(raw_data.get("max_actions_per_run", 150)),
        max_candidates_per_run=int(raw_data.get("max_candidates_per_run", 120)),
        max_notes_per_llm_batch=int(raw_data.get("max_notes_per_llm_batch", 8)),
        max_note_body_chars=int(raw_data.get("max_note_body_chars", 6000)),
        use_llm=bool(raw_data.get("use_llm", True)),
        fallback_to_heuristics=bool(raw_data.get("fallback_to_heuristics", True)),
        rag_enabled=bool(raw_data.get("rag_enabled", True)),
        rag_config_path=rag_config_path,
        rag_probe_queries=tuple(str(item).strip() for item in probe_queries if str(item).strip()),
        rag_top_k_per_query=int(raw_data.get("rag_top_k_per_query", 12)),
        rag_probe_distance_max=float(raw_data.get("rag_probe_distance_max", 0.55)),
        rag_index_full_pass=bool(raw_data.get("rag_index_full_pass", True)),
        rag_full_pass_max_notes=int(raw_data.get("rag_full_pass_max_notes", 0)),
        rag_context=load_rag_context_options(raw_data),
    )

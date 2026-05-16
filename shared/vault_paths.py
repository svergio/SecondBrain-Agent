from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class VaultPaths:
    raw_dir: Path
    processed_dir: Path
    incoming_dir: Path
    incoming_processed_dir: Path
    wiki_root: Path
    mocs_dir: Path
    projects_dir: Path
    wiki_system_dir: Path
    research_dir: Path
    rag_dir: Path

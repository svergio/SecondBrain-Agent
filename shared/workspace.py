from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from shared.vault_paths import VaultPaths


_REPO_ROOT = Path(__file__).resolve().parents[1]
_PATHS_LOCAL = _REPO_ROOT / "config" / "paths.local.yaml"


def repo_root() -> Path:
    return _REPO_ROOT


def _load_paths_local() -> dict[str, Any]:
    if not _PATHS_LOCAL.exists():
        return {}
    parsed = yaml.safe_load(_PATHS_LOCAL.read_text(encoding="utf-8")) or {}
    return parsed if isinstance(parsed, dict) else {}


def vault_root() -> Path:
    env = os.getenv("SECOND_BRAIN_VAULT_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    local = _load_paths_local().get("vault_root")
    if local:
        return Path(str(local)).expanduser()
    return (repo_root().parent / "SecondBrain").resolve()


def scan_roots() -> tuple[Path, ...]:
    env = os.getenv("SECOND_BRAIN_SCAN_ROOTS", "").strip()
    if env:
        parts = [item.strip() for item in env.replace(";", ",").split(",") if item.strip()]
        if parts:
            return tuple(Path(item).expanduser() for item in parts)
    local = _load_paths_local().get("scan_roots")
    if isinstance(local, list) and local:
        return tuple(Path(str(item)).expanduser() for item in local)
    return (repo_root().parent, vault_root().parent)


def build_vault_paths() -> VaultPaths:
    root = vault_root()
    return VaultPaths(
        raw_dir=root / "raw",
        processed_dir=root / "raw" / "processed",
        incoming_dir=root / "raw" / "incoming",
        incoming_processed_dir=root / "raw" / "incoming" / "processed",
        wiki_root=root / "wiki",
        mocs_dir=root / "MOCs",
        projects_dir=root / "Projects",
        wiki_system_dir=root / "wiki" / "System",
        research_dir=root / "Research",
        rag_dir=root / "rag",
    )


def rules_path(filename: str) -> Path:
    return repo_root() / "rules" / filename


def agent_log_dir() -> Path:
    env = os.getenv("SECOND_BRAIN_LOG_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    local = _load_paths_local().get("log_dir")
    if local:
        return Path(str(local)).expanduser()
    return repo_root() / "logs"

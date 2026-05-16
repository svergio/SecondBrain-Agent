from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shared.workspace import build_vault_paths, vault_root


@dataclass(frozen=True)
class RagConfig:
    vault_root: Path
    vault_dirs: tuple[Path, ...]
    smart_env_dir: Path
    embedding_model_key: str
    require_obsidian: bool
    reindex_wait_sec: int
    reindex_poll_sec: int
    source_preview_chars: int
    top_k: int

    @property
    def smart_env_multi_dir(self) -> Path:
        return self.smart_env_dir / "multi"

    @property
    def smart_env_settings_path(self) -> Path:
        return self.smart_env_dir / "smart_env.json"


def _as_path(value: str | Path) -> Path:
    return Path(value)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def load_config(config_path: Path | None = None) -> RagConfig:
    defaults = build_vault_paths()
    root = vault_root()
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
    vault_dirs = tuple(_as_path(item) for item in raw_data.get("vault_dirs", default_dirs))

    env_wait = os.getenv("SMART_CONNECTIONS_WAIT_SEC", "").strip()
    env_require = os.getenv("SMART_CONNECTIONS_REQUIRE_OBSIDIAN", "").strip()
    return RagConfig(
        vault_root=root,
        vault_dirs=vault_dirs,
        smart_env_dir=_as_path(raw_data.get("smart_env_dir", root / ".smart-env")),
        embedding_model_key=str(
            raw_data.get("embedding_model_key", os.getenv("SMART_CONNECTIONS_MODEL_KEY", "TaylorAI/bge-micro-v2"))
        ),
        require_obsidian=_as_bool(
            env_require if env_require else raw_data.get("require_obsidian", True),
            default=True,
        ),
        reindex_wait_sec=int(raw_data.get("reindex_wait_sec", env_wait or 300)),
        reindex_poll_sec=int(raw_data.get("reindex_poll_sec", os.getenv("SMART_CONNECTIONS_POLL_SEC", "3"))),
        source_preview_chars=int(raw_data.get("source_preview_chars", 1800)),
        top_k=int(raw_data.get("top_k", 6)),
    )

from __future__ import annotations

import platform
import subprocess
import time
from dataclasses import dataclass

from rag.config import RagConfig
from rag.smart_connections.loader import list_indexed_source_paths


@dataclass(frozen=True)
class SmartEnvSnapshot:
    sources_count: int
    newest_mtime: float


def is_obsidian_running() -> bool:
    system = platform.system().lower()
    try:
        if "windows" in system:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Obsidian.exe"],
                capture_output=True,
                text=True,
                check=False,
            )
            return "Obsidian.exe" in out.stdout
        out = subprocess.run(
            ["pgrep", "-f", "Obsidian"],
            capture_output=True,
            text=True,
            check=False,
        )
        return out.returncode == 0 and bool(out.stdout.strip())
    except Exception:
        return False


def take_snapshot(cfg: RagConfig) -> SmartEnvSnapshot:
    if not cfg.smart_env_multi_dir.exists():
        return SmartEnvSnapshot(sources_count=0, newest_mtime=0.0)
    files = list(cfg.smart_env_multi_dir.glob("*.ajson"))
    newest_mtime = 0.0
    for path in files:
        try:
            newest_mtime = max(newest_mtime, path.stat().st_mtime)
        except Exception:
            continue
    return SmartEnvSnapshot(
        sources_count=len(list_indexed_source_paths(cfg)),
        newest_mtime=newest_mtime,
    )


def ensure_index_ready(cfg: RagConfig) -> SmartEnvSnapshot:
    if not cfg.smart_env_dir.exists():
        raise FileNotFoundError(f"Smart Connections dir not found: {cfg.smart_env_dir}")
    if not cfg.smart_env_settings_path.exists():
        raise FileNotFoundError(f"Smart Connections settings missing: {cfg.smart_env_settings_path}")
    if not cfg.smart_env_multi_dir.exists():
        raise FileNotFoundError(f"Smart Connections embeddings dir missing: {cfg.smart_env_multi_dir}")
    if cfg.require_obsidian and not is_obsidian_running():
        raise RuntimeError("Obsidian is not running. Start Obsidian with this vault before pipeline run.")
    return take_snapshot(cfg)


def wait_for_reindex(
    cfg: RagConfig,
    *,
    baseline: SmartEnvSnapshot | None = None,
    timeout_sec: int | None = None,
) -> SmartEnvSnapshot:
    initial = baseline or ensure_index_ready(cfg)
    timeout = timeout_sec if timeout_sec is not None else cfg.reindex_wait_sec
    started = time.monotonic()
    while True:
        current = ensure_index_ready(cfg)
        changed = current.newest_mtime > initial.newest_mtime + 1e-6 or current.sources_count > initial.sources_count
        if baseline is None or changed:
            return current
        if time.monotonic() - started >= timeout:
            raise TimeoutError(
                "Timed out waiting for Smart Connections reindex update. Keep Obsidian open and re-run."
            )
        time.sleep(max(1, cfg.reindex_poll_sec))

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_EXCLUDED_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "venv",
    ".venv",
    "dist",
    "build",
    "target",
}


DEFAULT_SENSITIVE_GLOBS = {
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*credentials*",
    "*secret*",
    "id_rsa",
    "id_ed25519",
}


@dataclass(frozen=True)
class FileWalkEntry:
    path: Path
    relative_path: Path
    size_bytes: int
    depth: int
    mtime_epoch: float


def _matches_any_glob(path: Path, globs: Iterable[str]) -> bool:
    path_str = path.as_posix()
    file_name = path.name
    for pattern in globs:
        if fnmatch.fnmatch(path_str, pattern) or fnmatch.fnmatch(file_name, pattern):
            return True
    return False


def iter_file_entries(
    *,
    root: Path,
    include_suffixes: set[str] | None = None,
    exclude_dir_names: set[str] | None = None,
    exclude_globs: list[str] | None = None,
    sensitive_globs: set[str] | None = None,
    max_file_size_bytes: int = 512_000,
    max_depth: int = 8,
    follow_symlinks: bool = False,
) -> Iterable[FileWalkEntry]:
    if not root.exists():
        return

    exclude_dirs = set(DEFAULT_EXCLUDED_DIR_NAMES)
    if exclude_dir_names:
        exclude_dirs.update(exclude_dir_names)

    globs = list(exclude_globs or [])
    sensitive = set(DEFAULT_SENSITIVE_GLOBS)
    if sensitive_globs:
        sensitive.update(sensitive_globs)

    normalized_suffixes = {suffix.lower() for suffix in include_suffixes or set()}

    for current_dir, dir_names, file_names in os.walk(root, followlinks=follow_symlinks):
        current_path = Path(current_dir)
        relative = current_path.relative_to(root)
        if len(relative.parts) > max_depth:
            dir_names[:] = []
            continue

        dir_names[:] = [
            directory
            for directory in dir_names
            if directory not in exclude_dirs
            and not _matches_any_glob(relative / directory, globs)
        ]

        for file_name in file_names:
            candidate = current_path / file_name
            rel_candidate = candidate.relative_to(root)

            if _matches_any_glob(rel_candidate, globs):
                continue
            if _matches_any_glob(candidate, sensitive):
                continue
            if normalized_suffixes and candidate.suffix.lower() not in normalized_suffixes:
                continue
            try:
                stat = candidate.stat()
                if stat.st_size > max_file_size_bytes:
                    continue
            except OSError:
                continue

            yield FileWalkEntry(
                path=candidate,
                relative_path=rel_candidate,
                size_bytes=int(stat.st_size),
                depth=len(rel_candidate.parts),
                mtime_epoch=float(stat.st_mtime),
            )


def iter_files(
    *,
    root: Path,
    include_suffixes: set[str] | None = None,
    exclude_dir_names: set[str] | None = None,
    exclude_globs: list[str] | None = None,
    sensitive_globs: set[str] | None = None,
    max_file_size_bytes: int = 512_000,
    max_depth: int = 8,
    follow_symlinks: bool = False,
) -> Iterable[Path]:
    for entry in iter_file_entries(
        root=root,
        include_suffixes=include_suffixes,
        exclude_dir_names=exclude_dir_names,
        exclude_globs=exclude_globs,
        sensitive_globs=sensitive_globs,
        max_file_size_bytes=max_file_size_bytes,
        max_depth=max_depth,
        follow_symlinks=follow_symlinks,
    ):
        yield entry.path

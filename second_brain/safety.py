from __future__ import annotations

from pathlib import Path

from . import config

def resolve_path(path_str: str) -> Path:
    path = Path(path_str).expanduser()
    if not path.is_absolute():
        path = (config.cwd() / path).resolve()
    else:
        path = path.resolve()
    roots = config.allowed_roots()
    if not any(path == root or root in path.parents for root in roots):
        raise PermissionError(f"Path outside allowed roots: {path}")
    return path


def _protected_folder_names() -> list[str]:
    return config.protected_folders() or ["Важно"]


def assert_writable(path: Path) -> None:
    posix = path.as_posix()
    for folder in _protected_folder_names():
        marker = f"/{folder}/"
        if marker in f"/{posix}/" or posix.endswith(f"/{folder}") or posix.endswith(folder):
            raise PermissionError(f"Writes to {folder} are forbidden: {path}")


def is_protected_vault_rel(rel_path: str) -> bool:
    norm = (rel_path or "").replace("\\", "/").lstrip("/")
    if not norm:
        return False
    for folder in _protected_folder_names():
        if norm == folder or norm.startswith(f"{folder}/") or f"/{folder}/" in f"/{norm}/":
            return True
    if norm.startswith("Экспорты"):
        return True
    if norm.startswith("Raw/скрины/"):
        return True
    return False


def assert_obsidian_writable(rel_path: str) -> None:
    if is_protected_vault_rel(rel_path):
        raise PermissionError(f"Writes to Важно are forbidden via Obsidian API: {rel_path}")


# Hybrid planner & curator may delete only under these vault-relative prefixes (files, not dirs).
PLANNER_DELETE_PREFIXES = (
    "Raw/",
    "Wiki/Terms/",
    "Wiki/_INVENTORY/",
    "Wiki/_drafts/",
    "Wiki/_machine/drafts/",
    "Creative/_drafts/",
    "Ideas/_drafts/",
)


def _planner_delete_raw_machine_ok() -> bool:
    from . import config

    return config.env("HYBRID_PLANNER_DELETE_RAW_MACHINE", "0").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _normalize_vault_rel(rel_path: str) -> str:
    """Resolve .. and return vault-relative posix path; reject escapes."""
    raw = (rel_path or "").replace("\\", "/").lstrip("/")
    if not raw or raw.endswith("/"):
        raise PermissionError("delete requires a file path")
    vault = config.vault_root().resolve()
    target = (vault / raw).resolve()
    try:
        return target.relative_to(vault).as_posix()
    except ValueError as exc:
        raise PermissionError(f"path outside vault: {rel_path}") from exc


def assert_planner_vault_delete(rel_path: str) -> None:
    """Planner/curator delete: Raw noise/duplicates and allowlisted drafts only."""
    norm = _normalize_vault_rel(rel_path)
    if is_protected_vault_rel(norm) and (
        any(
            norm == f or norm.startswith(f"{f}/") or f"/{f}/" in f"/{norm}/"
            for f in _protected_folder_names()
        )
    ):
        raise PermissionError(f"delete forbidden in protected folder: {rel_path}")
    if norm.startswith("Экспорты"):
        raise PermissionError(f"delete forbidden in Экспорты чатов: {rel_path}")
    if norm.startswith("Raw/_") and not norm.startswith("Raw/_machine/"):
        raise PermissionError(f"delete forbidden for Raw index/schema files: {rel_path}")
    if norm.startswith("Raw/скрины/"):
        raise PermissionError(f"delete forbidden in Raw/скрины source folder: {rel_path}")
    if norm.startswith("Raw/_machine/") and not _planner_delete_raw_machine_ok():
        raise PermissionError("delete in Raw/_machine disabled (set HYBRID_PLANNER_DELETE_RAW_MACHINE=1)")
    for prefix in PLANNER_DELETE_PREFIXES:
        if norm.startswith(prefix):
            return
    raise PermissionError(
        f"delete not allowlisted for planner: {rel_path} "
        f"(allowed prefixes: {', '.join(PLANNER_DELETE_PREFIXES)})"
    )


def assert_family_note_rel(rel_path: str, *, allow_promotion: bool = False) -> str:
    """Normalize and verify a vault-relative path is under a writable family root."""
    norm = (rel_path or "").replace("\\", "/").lstrip("/")
    if not norm or not norm.endswith(".md"):
        raise PermissionError(f"family note must be a .md file: {rel_path}")
    if is_protected_vault_rel(norm):
        raise PermissionError(f"family note path is protected: {rel_path}")
    if norm.startswith("Экспорты") or norm.startswith("Raw/") or norm.startswith("Wiki/"):
        raise PermissionError(f"not a family note path: {rel_path}")
    top = norm.split("/", 1)[0]
    families = set(config.vault_families())
    if allow_promotion:
        families.add("Promotion")
    if top not in families:
        raise PermissionError(f"path not under vault family roots: {rel_path}")
    if Path(norm).name.startswith("_"):
        raise PermissionError(f"hub/index notes are not movable via family-review: {rel_path}")
    return norm


def assert_family_move_delete(rel_path: str) -> str:
    """Allow deleting the source file after a successful family-review move (snapshot required upstream)."""
    return assert_family_note_rel(rel_path, allow_promotion=False)

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from pathlib import Path

from . import config

_SECRET_PATTERNS = (
    ("recovery_phrase", re.compile(r"(?i)(recovery key|ключ восстановления|seed phrase|сид-фраз|mnemonic phrase|приватный ключ)")),
    ("credential_assignment", re.compile(r"(?i)\b(password|passwd|пароль|api[_-]?key|secret[_-]?key|access[_-]?token)\b\s*[:=]\s*\S{6,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("provider_token", re.compile(r"\b(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})\b")),
)
_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{32,100}={0,2}(?![A-Za-z0-9+/=])")
_HIT_NAMES = frozenset(
    {
        "recovery_phrase",
        "credential_assignment",
        "private_key_block",
        "provider_token",
        "base64_key",
    }
)


def _looks_like_key(token: str) -> bool:
    # Paths and slugs also match the base64 alphabet; real keys mix cases, digits and +/= padding.
    return (
        ("+" in token or token.endswith("="))
        and any(c.isdigit() for c in token)
        and any(c.isupper() for c in token)
        and any(c.islower() for c in token)
    )


_URL_RE = re.compile(r"https?://\S+")


def secret_hits(text: str) -> list[str]:
    hits = [name for name, pattern in _SECRET_PATTERNS if pattern.search(text or "")]
    # URL paths and query strings (MORE+THAN, ?id=) satisfy the key heuristic; they are public links, not keys.
    without_urls = _URL_RE.sub(" ", text or "")
    if any(_looks_like_key(m.group(0)) for m in _BASE64_RE.finditer(without_urls)):
        hits.append("base64_key")
    return hits


def _public_hit_names(hits: list[str]) -> list[str]:
    return [name for name in hits if name in _HIT_NAMES]


def flag_needs_review(vault: Path, rel: str, *, reason: str, hits: list[str]) -> None:
    path = vault / "Raw" / "_machine" / "needs-review.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    labels = _public_hit_names(hits)
    row = {
        "ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rel": rel,
        "reason": reason,
        "hits": labels,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    logging.warning("kept %s for review: %s (%s hit kinds)", rel, reason, len(labels))


def secret_review_rels(vault: Path) -> set[str]:
    path = vault / "Raw" / "_machine" / "needs-review.jsonl"
    if not path.is_file():
        return set()
    rels: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("reason") == "secrets" and row.get("rel"):
            rels.add(str(row["rel"]))
    return rels


def still_has_secrets(vault: Path, rel: str) -> bool:
    path = vault / rel
    if not path.is_file():
        return False
    return bool(secret_hits(path.read_text(encoding="utf-8", errors="replace")))


def raw_delete_blocked(vault: Path, rel: str) -> bool:
    path = vault / rel
    if not rel.startswith("Raw/") or not path.is_file():
        return False
    hits = secret_hits(path.read_text(encoding="utf-8", errors="replace"))
    if hits:
        flag_needs_review(vault, rel, reason="secrets", hits=hits)
    return bool(hits)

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

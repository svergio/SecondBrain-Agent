from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rag.config import RagConfig


@dataclass(frozen=True)
class SmartSource:
    source_path: str
    note_title: str
    text: str
    headings_path: str
    tags: str
    vector: tuple[float, ...]


def _safe_read_text(path: Path, *, fallback: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return fallback


def _parse_ajson_payload(path: Path) -> dict[str, Any]:
    raw = _safe_read_text(path)
    if not raw.strip():
        return {}
    candidates = [raw, "{" + raw + "}"]
    lines = [line.strip().rstrip(",") for line in raw.splitlines() if line.strip()]
    if lines:
        candidates.append("{" + ",".join(lines) + "}")
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except Exception:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _resolve_model_key(cfg: RagConfig, smart_env_settings: dict[str, Any], embeddings: dict[str, Any]) -> str:
    if cfg.embedding_model_key:
        return cfg.embedding_model_key
    key = (
        smart_env_settings.get("smart_sources", {})
        .get("embed_model", {})
        .get("transformers", {})
        .get("model_key", "")
    )
    if isinstance(key, str) and key:
        return key
    if embeddings:
        return str(next(iter(embeddings.keys())))
    return ""


def _extract_vector(payload: dict[str, Any], *, model_key: str) -> tuple[float, ...]:
    embeddings = payload.get("embeddings")
    if not isinstance(embeddings, dict) or not embeddings:
        return ()
    if model_key and model_key in embeddings:
        source = embeddings.get(model_key)
    else:
        source = next(iter(embeddings.values()))
    if not isinstance(source, dict):
        return ()
    vec = source.get("vec")
    if not isinstance(vec, list):
        return ()
    out: list[float] = []
    for item in vec:
        try:
            out.append(float(item))
        except Exception:
            return ()
    return tuple(out)


def _resolve_source_path(vault_root: Path, raw_path: str) -> Path | None:
    if not raw_path.strip():
        return None
    candidate = Path(raw_path.strip())
    if candidate.is_absolute():
        return candidate.resolve()
    return (vault_root / candidate).resolve()


def _iter_smart_source_records(cfg: RagConfig) -> list[tuple[str, dict[str, Any]]]:
    records: list[tuple[str, dict[str, Any]]] = []
    if not cfg.smart_env_multi_dir.exists():
        return records
    for path in sorted(cfg.smart_env_multi_dir.glob("*.ajson")):
        payload = _parse_ajson_payload(path)
        for key, value in payload.items():
            if not isinstance(key, str) or not key.startswith("smart_sources:"):
                continue
            if isinstance(value, dict):
                records.append((key, value))
    return records


def load_smart_env_settings(cfg: RagConfig) -> dict[str, Any]:
    if not cfg.smart_env_settings_path.exists():
        return {}
    try:
        payload = json.loads(cfg.smart_env_settings_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def list_indexed_source_paths(cfg: RagConfig) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for _, value in _iter_smart_source_records(cfg):
        source_path = _resolve_source_path(cfg.vault_root, str(value.get("path", "")))
        if source_path is None:
            continue
        key = str(source_path)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(key)
    return ordered


def load_smart_sources(cfg: RagConfig) -> list[SmartSource]:
    settings = load_smart_env_settings(cfg)
    out: list[SmartSource] = []
    for _, value in _iter_smart_source_records(cfg):
        source_rel = str(value.get("path", "")).strip()
        source_path = _resolve_source_path(cfg.vault_root, source_rel)
        if source_path is None:
            continue
        embeddings = value.get("embeddings")
        if not isinstance(embeddings, dict):
            continue
        model_key = _resolve_model_key(cfg, settings, embeddings)
        vector = _extract_vector(value, model_key=model_key)
        if not vector:
            continue
        note_text = _safe_read_text(source_path)
        if cfg.source_preview_chars > 0 and len(note_text) > cfg.source_preview_chars:
            note_text = note_text[: cfg.source_preview_chars]
        out.append(
            SmartSource(
                source_path=str(source_path),
                note_title=source_path.stem,
                text=note_text,
                headings_path="",
                tags="",
                vector=vector,
            )
        )
    return out

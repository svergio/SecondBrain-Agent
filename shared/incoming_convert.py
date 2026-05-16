from __future__ import annotations

import base64
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ollama import Client
import pymupdf4llm

from agents.secondbrain.config import SecondBrainConfig
from shared.paths import slugify


LOGGER = logging.getLogger(__name__)
SUPPORTED_EXTENSIONS = {".pdf", ".docx"}

_VISION_PROMPT = (
    "Transcribe all visible text from this document page into Markdown. "
    "Preserve headings as ## / ### and list items. "
    "If there are charts, diagrams, or non-text visuals, add a short factual description. "
    "Do not invent values, labels, or conclusions. If unreadable, write UNREADABLE."
)


def _vision_model_name() -> str:
    return os.getenv("INCOMING_PDF_VISION_MODEL", "qwen2.5vl:7b").strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _pdf_write_images_enabled() -> bool:
    return _env_bool("INCOMING_PDF_WRITE_IMAGES", False)


def _pdf_page_chunks_enabled() -> bool:
    return _env_bool("INCOMING_PDF_PAGE_CHUNKS", False)


def _pdf_vision_min_chars() -> int:
    return _env_int("INCOMING_PDF_VISION_MIN_CHARS", 50)


def _pdf_force_vlm() -> bool:
    return _env_bool("INCOMING_PDF_FORCE_VLM", False)


def _pdf_vlm_enabled() -> bool:
    if _pdf_force_vlm():
        return True
    return _env_bool("INCOMING_PDF_USE_VLM", True)


def _pdf_image_root(config: SecondBrainConfig) -> Path:
    return config.raw_dir / ".incoming_pdf_images"


def _pdf_page_count(path: Path) -> int:
    import fitz

    doc = fitz.open(str(path))
    try:
        return len(doc)
    finally:
        doc.close()


def _flatten_markdown(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    chunks.append(text)
            elif isinstance(item, dict):
                text = str(item.get("text", "")).strip()
                if text:
                    chunks.append(text)
        return "\n\n".join(chunks).strip()
    return str(value).strip()


def extract_pdf_markdown_pymupdf4llm(
    path: Path,
    *,
    image_dir: Path | None,
    write_images: bool,
    page_chunks: bool,
) -> str:
    kwargs: dict[str, Any] = {
        "page_chunks": page_chunks,
    }
    if write_images and image_dir is not None:
        image_dir.mkdir(parents=True, exist_ok=True)
        kwargs["write_images"] = True
        kwargs["image_path"] = str(image_dir)
    md = pymupdf4llm.to_markdown(str(path), **kwargs)
    return _flatten_markdown(md)


def _pdf_text_is_strong(text: str, page_count: int) -> bool:
    min_chars = _pdf_vision_min_chars()
    threshold = max(1, page_count) * min_chars
    return len(text.strip()) >= threshold


def extract_pdf_text_vision(path: Path, *, ollama_host: str, model: str) -> str:
    if not model:
        return ""
    import fitz

    client = Client(host=ollama_host)
    doc = fitz.open(str(path))
    parts: list[str] = []
    try:
        for index in range(len(doc)):
            page = doc[index]
            matrix = fitz.Matrix(2.0, 2.0)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            png = pix.tobytes("png")
            b64 = base64.standard_b64encode(png).decode("ascii")
            response: dict[str, Any] = client.chat(
                model=model,
                messages=[
                    {"role": "system", "content": "You output only the requested transcription."},
                    {
                        "role": "user",
                        "content": _VISION_PROMPT,
                        "images": [b64],
                    },
                ],
                options={"temperature": 0.1},
            )
            msg = response.get("message", {})
            content = (msg.get("content") or "").strip()
            if content:
                parts.append(f"## Page {index + 1}\n\n{content}")
    finally:
        doc.close()
    return "\n\n".join(parts).strip()


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return directory / f"{stem}-{stamp}{suffix}"


def extract_pdf_text(path: Path, *, config: SecondBrainConfig, slug: str) -> str:
    page_count = _pdf_page_count(path)
    vision_model = _vision_model_name()
    use_vlm = _pdf_vlm_enabled() and bool(vision_model)

    if _pdf_force_vlm():
        if not vision_model:
            LOGGER.warning("INCOMING_PDF_FORCE_VLM is set but INCOMING_PDF_VISION_MODEL is empty: %s", path)
            return ""
        try:
            LOGGER.info("Using VLM-only conversion for %s (pages=%s)", path, page_count)
            return extract_pdf_text_vision(path, ollama_host=config.ollama_host, model=vision_model)
        except Exception as exc:
            LOGGER.exception("Vision OCR failed for %s: %s", path, exc)
            return ""

    image_dir = _pdf_image_root(config) / slug if _pdf_write_images_enabled() else None
    tier1 = extract_pdf_markdown_pymupdf4llm(
        path,
        image_dir=image_dir,
        write_images=_pdf_write_images_enabled(),
        page_chunks=_pdf_page_chunks_enabled(),
    )
    if tier1 and _pdf_text_is_strong(tier1, page_count):
        return tier1

    if not use_vlm:
        LOGGER.warning(
            "PDF markdown is weak and VLM is disabled (INCOMING_PDF_USE_VLM=false): %s",
            path,
        )
        return tier1.strip() if tier1 else ""

    try:
        LOGGER.info(
            "Using VLM fallback for %s (chars=%s, pages=%s)",
            path,
            len(tier1.strip()),
            page_count,
        )
        vision_text = extract_pdf_text_vision(path, ollama_host=config.ollama_host, model=vision_model)
        return vision_text or (tier1.strip() if tier1 else "")
    except Exception as exc:
        LOGGER.exception("Vision OCR failed for %s: %s", path, exc)
        return tier1.strip() if tier1 else ""


def extract_docx_text(path: Path) -> str:
    from docx import Document

    document = Document(str(path))
    chunks: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if text:
            chunks.append(text)
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                chunks.append(" | ".join(cells))
    return "\n\n".join(chunks).strip()


def _extract_text(path: Path, config: SecondBrainConfig, slug: str) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf_text(path, config=config, slug=slug)
    if suffix == ".docx":
        return extract_docx_text(path)
    raise ValueError(f"Unsupported incoming file extension: {path.suffix}")


def _render_markdown(text: str, source_path: Path) -> str:
    stamp = datetime.now(timezone.utc).isoformat()
    return (
        "---\n"
        f"title: {source_path.stem}\n"
        f"source_file: {source_path}\n"
        f"converted_at: {stamp}\n"
        "converted_by: incoming-convert\n"
        "tags:\n"
        "  - incoming\n"
        "---\n\n"
        f"{text.strip()}\n"
    )


def _move_to_processed(source_path: Path, config: SecondBrainConfig) -> Path:
    config.incoming_processed_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(config.incoming_processed_dir, source_path.stem, source_path.suffix)
    shutil.move(str(source_path), str(target))
    return target


def convert_incoming(config: SecondBrainConfig) -> int:
    config.raw_dir.mkdir(parents=True, exist_ok=True)
    config.incoming_dir.mkdir(parents=True, exist_ok=True)
    config.incoming_processed_dir.mkdir(parents=True, exist_ok=True)

    converted = 0
    for candidate in sorted(config.incoming_dir.rglob("*")):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            candidate.resolve().relative_to(config.incoming_processed_dir.resolve())
            continue
        except ValueError:
            pass

        stem = slugify(candidate.stem)
        try:
            text = _extract_text(candidate, config, stem)
        except Exception as exc:
            LOGGER.exception("Failed to extract text from %s: %s", candidate, exc)
            continue
        if not text.strip():
            LOGGER.warning("Incoming file produced empty text, keep in queue: %s", candidate)
            continue

        markdown_path = _unique_path(config.raw_dir, stem, ".md")
        markdown_path.write_text(_render_markdown(text, candidate), encoding="utf-8")
        try:
            _move_to_processed(candidate, config)
            converted += 1
            LOGGER.info("Converted incoming file %s -> %s", candidate, markdown_path)
        except Exception as exc:
            LOGGER.exception("Converted markdown but failed moving source %s: %s", candidate, exc)
    return converted

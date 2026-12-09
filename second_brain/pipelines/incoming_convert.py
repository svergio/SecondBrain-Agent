from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..tools import tool_obsidian_put

LOGGER = logging.getLogger(__name__)
SUPPORTED_EXTENSIONS = {".pdf", ".docx"}

_VISION_PROMPT = (
    "Transcribe all visible text from this document page into Markdown. "
    "Preserve headings as ## / ### and list items. "
    "If there are charts, diagrams, or non-text visuals, add a short factual description. "
    "Do not invent values, labels, or conclusions. If unreadable, write UNREADABLE."
)


def incoming_dir(vault: Path) -> Path:
    return Path(vault) / "Raw" / "incoming"


def incoming_processed_dir(vault: Path) -> Path:
    return incoming_dir(vault) / "_processed"


def incoming_pdf_image_root(vault: Path) -> Path:
    return Path(vault) / "Raw" / ".incoming_pdf_images"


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


def _slugify(value: str) -> str:
    lowered = value.lower().strip()
    lowered = re.sub(r"[^\w\s-]", "", lowered, flags=re.UNICODE)
    lowered = re.sub(r"[\s_]+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered)
    return lowered.strip("-")[:120] or "note"


def _pdf_write_images_enabled() -> bool:
    return _env_bool("INCOMING_PDF_WRITE_IMAGES", False)


def _pdf_page_chunks_enabled() -> bool:
    return _env_bool("INCOMING_PDF_PAGE_CHUNKS", False)


def _pdf_vision_min_chars() -> int:
    yaml_default = config.incoming_convert_setting("pdf_vision_min_chars", default=50)
    try:
        default = int(yaml_default)
    except (TypeError, ValueError):
        default = 50
    return _env_int("INCOMING_PDF_VISION_MIN_CHARS", default)


def _pdf_force_vlm() -> bool:
    return _env_bool("INCOMING_PDF_FORCE_VLM", False)


def _pdf_vlm_enabled() -> bool:
    if _pdf_force_vlm():
        return True
    yaml_default = config.incoming_convert_setting("pdf_use_vlm", default=True)
    default = bool(yaml_default) if not isinstance(yaml_default, str) else yaml_default.lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    return _env_bool("INCOMING_PDF_USE_VLM", default)


def _vision_model_name() -> str:
    return (
        os.getenv("INCOMING_PDF_VISION_MODEL", "").strip()
        or config.vision_model()
        or config.DEFAULT_VISION_MODEL
    )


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
    import pymupdf4llm

    kwargs: dict[str, Any] = {"page_chunks": page_chunks}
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


def extract_pdf_text_vision(path: Path, *, model: str) -> str:
    if not model:
        return ""
    import fitz

    from .vlm_ingest import _chat_vision

    doc = fitz.open(str(path))
    parts: list[str] = []
    try:
        for index in range(len(doc)):
            page = doc[index]
            matrix = fitz.Matrix(2.0, 2.0)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            png = pix.tobytes("png")
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp.write(png)
                tmp_path = Path(tmp.name)
            try:
                content = _chat_vision(
                    _VISION_PROMPT,
                    tmp_path,
                    model=model,
                    max_tokens=1200,
                    thinking=False,
                    retries=1,
                ).strip()
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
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


def extract_pdf_text(path: Path, *, vault: Path, slug: str) -> str:
    page_count = _pdf_page_count(path)
    vision_model = _vision_model_name()
    use_vlm = _pdf_vlm_enabled() and bool(vision_model)

    if _pdf_force_vlm():
        if not vision_model:
            LOGGER.warning("INCOMING_PDF_FORCE_VLM set but vision model empty: %s", path)
            return ""
        try:
            LOGGER.info("Using VLM-only conversion for %s (pages=%s)", path, page_count)
            return extract_pdf_text_vision(path, model=vision_model)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Vision OCR failed for %s: %s", path, exc)
            return ""

    image_dir = incoming_pdf_image_root(vault) / slug if _pdf_write_images_enabled() else None
    tier1 = extract_pdf_markdown_pymupdf4llm(
        path,
        image_dir=image_dir,
        write_images=_pdf_write_images_enabled(),
        page_chunks=_pdf_page_chunks_enabled(),
    )
    if tier1 and _pdf_text_is_strong(tier1, page_count):
        return tier1

    if not use_vlm:
        LOGGER.warning("PDF markdown weak and VLM disabled: %s", path)
        return tier1.strip() if tier1 else ""

    try:
        LOGGER.info(
            "Using VLM fallback for %s (chars=%s, pages=%s)",
            path,
            len(tier1.strip()),
            page_count,
        )
        vision_text = extract_pdf_text_vision(path, model=vision_model)
        return vision_text or (tier1.strip() if tier1 else "")
    except Exception as exc:  # noqa: BLE001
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


def _extract_text(path: Path, vault: Path, slug: str) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf_text(path, vault=vault, slug=slug)
    if suffix == ".docx":
        return extract_docx_text(path)
    raise ValueError(f"Unsupported incoming file extension: {path.suffix}")


def _render_markdown(text: str, source_path: Path) -> str:
    stamp = datetime.now(timezone.utc).isoformat()
    return (
        "---\n"
        f"title: {source_path.stem}\n"
        f"source_file: {source_path.name}\n"
        f"converted_at: {stamp}\n"
        "converted_by: incoming-convert\n"
        "tags:\n"
        "  - incoming\n"
        "---\n\n"
        f"{text.strip()}\n"
    )


def _move_to_processed(source_path: Path, vault: Path) -> Path:
    dest_dir = incoming_processed_dir(vault)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(dest_dir, source_path.stem, source_path.suffix)
    shutil.move(str(source_path), str(target))
    return target


def convert_incoming(vault: Path) -> dict[str, Any]:
    """Convert Raw/incoming PDF/DOCX → Raw/*.md; move sources to Raw/incoming/_processed."""
    root = Path(vault)
    raw_dir = root / "Raw"
    src_dir = incoming_dir(root)
    processed = incoming_processed_dir(root)
    raw_dir.mkdir(parents=True, exist_ok=True)
    src_dir.mkdir(parents=True, exist_ok=True)
    processed.mkdir(parents=True, exist_ok=True)

    converted = 0
    skipped_empty = 0
    errors: list[str] = []
    outputs: list[str] = []

    for candidate in sorted(src_dir.rglob("*")):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            candidate.resolve().relative_to(processed.resolve())
            continue
        except ValueError:
            pass

        stem = _slugify(candidate.stem)
        try:
            text = _extract_text(candidate, root, stem)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Failed to extract text from %s: %s", candidate, exc)
            errors.append(f"{candidate.name}: {type(exc).__name__}: {exc}")
            continue
        if not text.strip():
            LOGGER.warning("Incoming file produced empty text, keep in queue: %s", candidate)
            skipped_empty += 1
            continue

        markdown_path = _unique_path(raw_dir, stem, ".md")
        rel = markdown_path.relative_to(root).as_posix()
        rendered = _render_markdown(text, candidate)
        prev_vault = os.environ.get("SECOND_BRAIN_VAULT")
        prev_key = os.environ.get("OBSIDIAN_API_KEY")
        is_temp_vault = not (root / ".obsidian").exists() and root.resolve() != config.vault_root().resolve()
        os.environ["SECOND_BRAIN_VAULT"] = str(root)
        if is_temp_vault and prev_key is not None:
            os.environ.pop("OBSIDIAN_API_KEY", None)
        try:
            tool_obsidian_put(rel, rendered)
        finally:
            if prev_vault is not None:
                os.environ["SECOND_BRAIN_VAULT"] = prev_vault
            else:
                os.environ.pop("SECOND_BRAIN_VAULT", None)
            if is_temp_vault and prev_key is not None:
                os.environ["OBSIDIAN_API_KEY"] = prev_key
        try:
            _move_to_processed(candidate, root)
            converted += 1
            outputs.append(rel)
            LOGGER.info("Converted incoming file %s -> %s", candidate.name, rel)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Converted markdown but failed moving source %s: %s", candidate, exc)
            errors.append(f"move {candidate.name}: {exc}")

    return {
        "ok": len(errors) == 0,
        "converted": converted,
        "skipped_empty": skipped_empty,
        "outputs": outputs,
        "errors": errors,
        "incoming_dir": str(src_dir),
        "processed_dir": str(processed),
    }


def maybe_convert_incoming(vault: Path) -> dict[str, Any] | None:
    """Run convert when SECOND_BRAIN_INCOMING_CONVERT=1; otherwise None."""
    raw = (config.env("SECOND_BRAIN_INCOMING_CONVERT", "0") or "0").strip().lower()
    if raw not in {"1", "true", "yes", "on"}:
        return None
    return convert_incoming(vault)

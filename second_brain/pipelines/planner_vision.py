"""Single-image VLM peek & multimodal validation for hybrid vision-peek command."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .vlm_ingest import (
    IMAGE_EXTS,
    _chat_vision,
    inbox_dir,
    validate_vlm_extraction,
    vision_model,
    vision_validator_model,
)


def run_planner_vision_peek(
    vault: Path,
    *,
    image_rel: str = "",
    prompt: str = "Опиши скриншот кратко для планирования второго мозга.",
    max_tokens: int = 500,
    validate: bool = True,
) -> dict[str, Any]:
    inbox = inbox_dir(vault)
    candidates: list[Path] = []
    if image_rel.strip():
        p = (vault / image_rel.strip().lstrip("/")).resolve()
        if p.is_file():
            candidates.append(p)
    elif inbox.is_dir():
        candidates = sorted(
            (p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
    if not candidates:
        screens_dir = vault / "Raw" / "скрины"
        if screens_dir.is_dir():
            candidates = sorted(
                (p for p in screens_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )
    if not candidates:
        return {"ok": False, "error": "no image in vlm-inbox, Raw/скрины, or path"}
    img = candidates[0]
    model = vision_model()
    text = _chat_vision(prompt, img, model=model, max_tokens=min(max_tokens, 600), thinking=False)
    validation = validate_vlm_extraction(img, text, validator_model=vision_validator_model()) if validate else None
    return {
        "ok": True,
        "image": str(img.relative_to(vault)),
        "model": model,
        "text": text,
        "validation": validation,
    }

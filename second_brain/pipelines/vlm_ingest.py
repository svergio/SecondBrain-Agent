"""Ingest and validate screenshots via configured vision + decision/tools vision validation.

Supports grouping related screenshots into a single Obsidian note with `![[Raw/скрины/...|600]]` embeds
and filtering out accidental/blank/noise screenshots.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..gpu_lock import acquire_gpu
from ..model_broker import ModelBroker
from ..obsidian_format import ensure_frontmatter, today_iso
from ..omlx_models import fetch_running_models, model_is_ready
from ..temporal import embed_screenshot_into_note, find_family_project_note
from ..thought_parse import extract_source_date
from ..tools import tool_obsidian_put

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def vision_model() -> str:
    return config.vision_model()


def vision_validator_model() -> str:
    return config.vision_validator_model()


def vision_api_base() -> str:
    """VLM runs on MainW llama-swap (same OpenAI base as text models)."""
    base = (
        config.env("LOCAL_VLM_BASE_URL")
        or config.env("OMLX_VISION_BASE_URL")
        or config.api_base()
    )
    return config.normalize_api_base(base)


def vision_api_key() -> str:
    return (
        config.env("LOCAL_VLM_API_KEY")
        or config.env("OMLX_VISION_API_KEY")
        or config.api_key()
        or "mainw"
    )


def inbox_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "vlm-inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def done_dir(vault: Path) -> Path:
    path = vault / "Raw" / "_machine" / "vlm-done"
    path.mkdir(parents=True, exist_ok=True)
    return path


def stage_screens_to_inbox(vault: Path, *, batch: int | None = None) -> dict[str, Any]:
    """Hardlink/copy next unprocessed screens from Raw/скрины into vlm-inbox."""
    import os

    if batch is None:
        raw = config.env("VLM_SCREEN_BATCH", "20")
        try:
            batch = max(1, int(raw or "20"))
        except ValueError:
            batch = 20
    rel = config.env("VLM_SCREEN_SOURCE", "Raw/скрины") or "Raw/скрины"
    src = vault / rel
    inbox = inbox_dir(vault)
    done = done_dir(vault)
    if not src.is_dir():
        return {"ok": False, "staged": 0, "reason": f"missing {rel}"}
    done_names = {p.name for p in done.iterdir() if p.is_file()} if done.is_dir() else set()
    cited: set[str] = set(done_names)
    name_re = re.compile(r"source_image:\s*`([^`]+)`|!\[\[(?:Raw/скрины/)?([^\]|]+)")
    for md in inbox.glob("vlm-*.md"):
        try:
            text = md.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in name_re.finditer(text):
            matched = m.group(1) or m.group(2) or ""
            if matched:
                cited.add(Path(matched).name)
        for line in text.splitlines()[:5]:
            if line.startswith("# VLM ingest — "):
                cited.add(line[len("# VLM ingest — ") :].strip())
    staged = 0
    for img in sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if staged >= batch:
            break
        dest = inbox / img.name
        if dest.exists() or img.name in cited:
            continue
        try:
            os.link(img, dest)
        except OSError:
            try:
                dest.write_bytes(img.read_bytes())
            except OSError as exc:
                logging.warning("vlm stage skip %s: %s", img.name, exc)
                continue
        staged += 1
    return {"ok": True, "staged": staged, "inbox": str(inbox), "source": rel}


def _resize_jpeg_bytes(path: Path, *, max_edge: int = 1280, quality: int = 70) -> bytes:
    """Downscale screenshots before base64 — full Retina PNGs (multi-MB) thrash MainW VRAM."""
    import io
    import subprocess
    import tempfile

    try:
        from PIL import Image

        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            edge = max(w, h)
            if edge > max_edge:
                scale = max_edge / float(edge)
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except Exception:  # noqa: BLE001
        pass

    # macOS fallback without Pillow
    try:
        with tempfile.TemporaryDirectory(prefix="vlm-resize-") as td:
            out = Path(td) / "out.jpg"
            cmd = [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                str(max(30, min(quality, 90))),
                "--resampleHeightWidthMax",
                str(max_edge),
                str(path),
                "--out",
                str(out),
            ]
            subprocess.run(cmd, check=True, capture_output=True, timeout=60)
            data = out.read_bytes()
            if data:
                return data
    except Exception as exc:  # noqa: BLE001
        logging.warning("sips resize failed for %s: %s", path.name, exc)

    raw = path.read_bytes()
    if len(raw) > 900_000:
        raise RuntimeError(
            f"image too large for VLM without resize: {path.name} ({len(raw)} bytes). "
            "Install Pillow in .venv-local-agent or ensure macOS sips works."
        )
    return raw


def _data_url(path: Path, *, max_edge: int = 1280) -> str:
    raw = _resize_jpeg_bytes(path, max_edge=max_edge)
    if raw[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    else:
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _vlm_prompt() -> str:
    return (
        "Разбери этот скриншот для инженерной базы знаний (Obsidian Second Brain).\n"
        "1. Какое приложение, сайт, терминал или интерфейс показан.\n"
        "2. Выпиши весь важный видимый текст, команды, ошибки, метрики, URL, названия моделей/сервисов.\n"
        "3. В чём техническая или практическая суть скриншота.\n"
        "Пиши чёткими маркированными пунктами без воды."
    )


def _is_noisy_vlm(text: str) -> bool:
    t = (text or "").strip().lower()
    if len(t) < 35:
        return True
    bad = (
        "изображение для второго мозга",
        "может использоваться для создания и управления",
        "включая второго мозга",
        "facts: none",
        "я не могу отвечать",
        "i cannot",
        "i'm unable",
        "извините, но я не могу",
    )
    if any(b in t for b in bad):
        return True
    words = t.split()
    if len(words) > 80 and len(set(words)) / max(len(words), 1) < 0.25:
        return True
    return False


def _looks_like_host_dead(exc: Exception) -> bool:
    msg = str(exc).lower()
    code = getattr(exc, "code", None)
    if code in (404, 502, 503, 504):
        return True
    return any(
        s in msg
        for s in (
            "503",
            "502",
            "504",
            "err_ngrok_3200",
            "ngrok-error-code",
            "endpoint is offline",
            "connection refused",
            "timed out",
            "error code: 404",
        )
    )


def _chat_vision(
    prompt: str,
    image_path: Path,
    *,
    model: str,
    max_tokens: int,
    thinking: bool = False,
    retries: int = 1,
) -> str:
    import time

    base = vision_api_base().rstrip("/")
    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "system",
                "content": "Отвечай точно по содержимому изображения. Без воды и без эха инструкций.",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _data_url(image_path)}},
                ],
            },
        ],
    }
    if not thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {vision_api_key()}",
    }
    if "ngrok" in base.lower():
        headers["ngrok-skip-browser-warning"] = "true"

    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=180) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"vlm empty choices: {data!r}"[:500])
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(str(block.get("text") or ""))
                    elif isinstance(block, str):
                        parts.append(block)
                text = "".join(parts).strip()
                if text:
                    return text
            text = str(content or "").strip()
            if text:
                return text
            return str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            # Do NOT hammer a dying MainW (503/ngrok offline) — that was hang #2
            if _looks_like_host_dead(exc):
                raise RuntimeError(
                    f"MainW dead/unavailable during VLM chat model={model}: {exc}. "
                    "Stop retries — restart LlamaSwap/ngrok on MainW before another hit."
                ) from exc
            code = getattr(exc, "code", None)
            if code not in (429,) and "429" not in str(exc):
                raise
            delay = min(15.0, 2.0 * (2**attempt))
            logging.warning(
                "vlm chat retry model=%s attempt=%d/%d after %s (sleep %.1fs)",
                model,
                attempt + 1,
                retries,
                exc,
                delay,
            )
            time.sleep(delay)
    raise RuntimeError(f"vlm chat failed after {retries} attempts: {last_exc}")


def _chat_text(
    prompt: str,
    *,
    model: str,
    max_tokens: int,
    thinking: bool = False,
) -> str:
    """Text-only validate — never re-load image into qwen4 (VRAM killer after VL swap)."""
    base = vision_api_base().rstrip("/")
    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "system",
                "content": "Отвечай строго JSON. Без воды.",
            },
            {"role": "user", "content": prompt},
        ],
    }
    if not thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {vision_api_key()}",
    }
    if "ngrok" in base.lower():
        headers["ngrok-skip-browser-warning"] = "true"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
        data = json.loads(resp.read().decode("utf-8"))
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"text validate empty choices: {data!r}"[:500])
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        return "".join(
            str(b.get("text") or "") if isinstance(b, dict) else str(b) for b in content
        ).strip()
    text = str(content or "").strip()
    if text:
        return text
    return str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()


def validate_vlm_extraction(
    image_path: Path,
    raw_extraction: str,
    *,
    validator_model: str = "",
    with_image: bool = False,
) -> dict[str, Any]:
    """Classify VLM text. Default is text-only (safe). with_image=True re-sends PNG to validator — VRAM risk."""
    vmodel = (validator_model or vision_validator_model()).strip()
    prompt = (
        "Ты валидатор второго мозга (куратор).\n"
        f"Файл скриншота: `{image_path.name}`\n"
        f"Первичное описание от VLM:\n{raw_extraction[:2000]}\n\n"
        "По описанию (без повторной загрузки картинки) верни ТОЛЬКО валидный JSON с ключами:\n"
        '{\n'
        '  "verdict": "keep" | "delete_noise",\n'
        '  "family": "live vault family name (e.g. Работа-DWH, Homelab, AI-Lab, Проекты-и-код) — never Startups or bare AI",\n'
        '  "topic_key": "короткий_ключ_темы_для_группировки_похожих_скринов (например: superset_docker, cursor_mcp, openwebui_models)",\n'
        '  "title": "Concrete topical note title (vault note language)",\n'
        '  "summary": "Проверенное резюме того, что на скриншоте (1-3 предложения)",\n'
        '  "corrected_points": ["точный факт 1", "точный факт 2"],\n'
        '  "target_note_hint": "имя/ключ существующей проектной заметки если очевидно, иначе пусто"\n'
        '}\n'
        'Ставь "delete_noise", только если скриншот пустой, случайный (рабочий стол без контента, капча, пустое окно) или не несёт знания.'
    )
    source_date = extract_source_date(path=image_path) or today_iso()
    try:
        if with_image:
            resp_text = _chat_vision(prompt, image_path, model=vmodel, max_tokens=500, thinking=False)
        else:
            resp_text = _chat_text(prompt, model=vmodel, max_tokens=500, thinking=False)
        cleaned = re.sub(r"^```(?:json)?\s*", "", resp_text.strip())
        cleaned = re.sub(r"\s*```$", "", cleaned)
        m = re.search(r"\{[\s\S]*\}", cleaned)
        data = json.loads(m.group(0) if m else cleaned)
        verdict = str(data.get("verdict") or "keep").strip().lower()
        if verdict not in ("keep", "delete_noise"):
            verdict = "keep"
        family = str(data.get("family") or "Homelab").strip()
        if family in {"AI", "Startups"}:
            family = "AI-Lab" if family == "AI" else "Проекты-и-код"
        topic_key = (
            re.sub(r"[^a-zA-Z0-9а-яА-Я_-]+", "_", str(data.get("topic_key") or "general").lower()).strip("_")
            or "general"
        )
        title = str(data.get("title") or f"Скриншот {image_path.stem}").strip()
        hint = str(data.get("target_note_hint") or "").strip()
        vault = config.vault_root()
        target_note = find_family_project_note(
            vault,
            family,
            topic_key=hint or topic_key,
            title=title,
        )
        return {
            "ok": True,
            "validator_model": vmodel,
            "mode": "vision" if with_image else "text",
            "verdict": verdict,
            "family": family,
            "topic_key": topic_key,
            "title": title,
            "summary": str(data.get("summary") or "").strip(),
            "corrected_points": [str(x) for x in (data.get("corrected_points") or []) if str(x).strip()],
            "source_date": source_date,
            "target_note": target_note,
        }
    except Exception as exc:  # noqa: BLE001
        logging.warning("vlm validation fallback (%s): %s", vmodel, exc)
        if _looks_like_host_dead(exc):
            raise
        return {
            "ok": False,
            "validator_model": vmodel,
            "mode": "heuristic",
            "verdict": "delete_noise" if _is_noisy_vlm(raw_extraction) else "keep",
            "family": "Homelab",
            "topic_key": "general",
            "title": f"Разбор скриншота {image_path.stem}",
            "summary": "",
            "corrected_points": [],
            "source_date": source_date,
            "target_note": None,
        }


def _iter_images(path: Path) -> list[Path]:
    if path.is_file():
        return [path] if path.suffix.lower() in IMAGE_EXTS else []
    if path.is_dir():
        return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
    return []


def _slug(value: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|#^\[\]]+", "-", (value or "").strip())
    s = re.sub(r"\s+", "-", s).strip(" .-")
    return s[:60] or "vlm"


def run_vlm_ingest(
    vault: Path,
    path: str | Path,
    *,
    model: str = "",
    validator_model: str = "",
    validate: bool = False,
    vision_validate: bool = False,
    group_related: bool = True,
    max_items: int = 2,
    max_tokens: int = 600,
) -> dict[str, Any]:
    """Phase rotate: (1) all OCR on qwen-vl, then (2) optional text validate on qwen4.

    vision_validate (re-send image to qwen4) stays forbidden — that froze MainW.
    Text validate after VL is a normal rotate_to phase (no image payload).
    """
    if vision_validate:
        raise RuntimeError(
            "vision_validate disabled: image+qwen4 after VL unload froze MainW. "
            "Use --validate for text-only phase-2 on qwen4 after VL batch."
        )
    if not config.probe_api_base(vision_api_base()):
        raise RuntimeError("MainW unreachable (GET /v1/models). No VLM, no swap.")
    lock = acquire_gpu(vault, "vlm-ingest")
    try:
        src = Path(path).expanduser().resolve()
        images = _iter_images(src)[: max(1, min(int(max_items), 3))]
        if not images:
            raise FileNotFoundError(f"no images under {src}")
        chosen = (model or vision_model()).strip()
        vmodel = (validator_model or vision_validator_model()).strip()
        ready = model_is_ready(chosen)
        running = fetch_running_models()
        logging.info(
            "vlm-ingest /running ready=%s loaded=%s want=%s",
            ready.get("ready"),
            ready.get("loaded"),
            chosen,
        )
        if not ready.get("ok"):
            raise RuntimeError(f"GET /running failed: {running.get('error') or ready}")
        prompt = _vlm_prompt()
        written: list[str] = []
        errors: list[str] = []
        rejected: list[str] = []
        noise_dir = vault / "Raw" / "_machine" / "vlm-noise"
        noise_dir.mkdir(parents=True, exist_ok=True)
        broker = ModelBroker(vault, swap_cooldown_sec=20.0)
        broker.clear_model_queue(chosen)
        broker.clear_model_queue(vmodel)

        # PHASE 1: entire OCR batch on qwen-vl (rotate into VL once, stay)
        logging.info("[vlm-ingest] PHASE1 rotate/drain vl=%s n=%d", chosen, len(images))
        extracted_rows: list[dict[str, Any]] = []
        for img in images:
            broker.enqueue(chosen, "vlm-extract", {"image": img.name})

        def _extract_handler(job: dict[str, Any]) -> dict[str, Any]:
            name = str((job.get("payload") or {}).get("image") or "")
            img = next((p for p in images if p.name == name), None)
            if img is None:
                raise FileNotFoundError(name)
            text = _chat_vision(prompt, img, model=chosen, max_tokens=min(max_tokens, 600), thinking=False)
            extracted_rows.append({"img": img, "raw_text": text})
            return {"ok": True, "image": name}

        extract_results = broker.drain_model_queue(chosen, _extract_handler, skip_lock=True)
        for row in extract_results:
            if not row.get("ok"):
                err = str(row.get("error") or "extract_failed")
                errors.append(err)
                if "MainW dead" in err or "ngrok offline" in err.lower() or "Refuse" in err:
                    raise RuntimeError(err)

        def _fallback_validation(img: Path, raw_text: str) -> dict[str, Any]:
            return {
                "ok": False,
                "validator_model": "heuristic",
                "mode": "heuristic",
                "verdict": "delete_noise" if _is_noisy_vlm(raw_text) else "keep",
                "family": "Homelab",
                "topic_key": re.sub(r"[^a-zA-Z0-9а-яА-Я_-]+", "_", img.stem[:24].lower()).strip("_") or "general",
                "title": f"Разбор скриншота {img.stem}",
                "summary": "",
                "corrected_points": [],
                "source_date": extract_source_date(path=img) or today_iso(),
                "target_note": None,
            }

        # PHASE 2 (opt-in): rotate once to qwen4, text-only classify whole batch (no images)
        if validate and vmodel and extracted_rows:
            logging.info(
                "[vlm-ingest] PHASE2 rotate/drain validator=%s (text-only, n=%d)",
                vmodel,
                len(extracted_rows),
            )
            for row in extracted_rows:
                broker.enqueue(vmodel, "vlm-validate-text", {"image": row["img"].name})

            def _validate_handler(job: dict[str, Any]) -> dict[str, Any]:
                name = str((job.get("payload") or {}).get("image") or "")
                row = next((r for r in extracted_rows if r["img"].name == name), None)
                if row is None:
                    raise FileNotFoundError(name)
                val = validate_vlm_extraction(
                    row["img"],
                    row["raw_text"],
                    validator_model=vmodel,
                    with_image=False,
                )
                row["validation"] = val
                return {"ok": True, "verdict": val.get("verdict")}

            broker.drain_model_queue(vmodel, _validate_handler, skip_lock=True)

        for row in extracted_rows:
            if "validation" not in row:
                row["validation"] = _fallback_validation(row["img"], row["raw_text"])

        # Phase 3: Group related screenshots by topic_key (or write noise to vlm-noise)
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in extracted_rows:
            img = row["img"]
            val = row.get("validation") or _fallback_validation(img, row["raw_text"])
            noisy = val.get("verdict") == "delete_noise" or _is_noisy_vlm(row["raw_text"])
            if noisy:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                name = f"vlm-{stamp}-{_slug(img.stem[:40])}.md"
                rel = f"Raw/_machine/vlm-noise/{name}"
                md = (
                    f"# VLM noise — {img.name}\n\n"
                    f"- ingested_at: {now_utc()}\n"
                    f"- model: `{chosen}`\n"
                    f"- validator: `{val.get('validator_model')}`\n"
                    f"- source_image: `{img}`\n"
                    f"- quality: `noise`\n\n"
                    f"## Описание\n\n{row['raw_text'].strip()}\n"
                )
                tool_obsidian_put(rel, md)
                rejected.append(rel)
                logging.warning("vlm-ingest NOISE -> %s", rel)
            else:
                key = val.get("topic_key") or img.stem
                if not group_related or key == "general":
                    key = f"single_{img.stem}"
                groups.setdefault(key, []).append(row)

            # Archive image out of inbox so next cycle does not re-run it
            if img.parent.resolve() == inbox_dir(vault).resolve():
                dest = done_dir(vault) / img.name
                try:
                    if not dest.exists():
                        img.replace(dest)
                    else:
                        img.unlink(missing_ok=True)
                except OSError as move_exc:
                    logging.warning("vlm archive %s: %s", img.name, move_exc)

        # Write into existing project notes when target_note is known; else vlm-inbox note
        embedded_into: list[str] = []
        for topic_key, items in groups.items():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            first_val = items[0]["validation"]
            family = first_val.get("family") or "Homelab"
            if family in {"AI", "Startups"}:
                family = "AI-Lab" if family == "AI" else "Проекты-и-код"
            title = first_val.get("title") or f"VLM разбор — {items[0]['img'].name}"
            if len(items) > 1:
                title = f"{title} ({len(items)} скриншота)"
            source_date = first_val.get("source_date") or extract_source_date(path=items[0]["img"]) or today_iso()
            target_note = first_val.get("target_note")
            if not target_note:
                target_note = find_family_project_note(
                    vault, family, topic_key=str(topic_key), title=title
                )

            patched_any = False
            if target_note:
                for it in items:
                    img_p: Path = it["img"]
                    v = it["validation"]
                    embed_target = f"Raw/скрины/{img_p.name}"
                    # Prefer archived/done image name under Raw/скрины if present
                    screens = vault / "Raw" / "скрины" / img_p.name
                    if screens.is_file():
                        embed_target = f"Raw/скрины/{img_p.name}"
                    res = embed_screenshot_into_note(
                        vault,
                        str(target_note),
                        image_rel=embed_target,
                        summary=str(v.get("summary") or ""),
                        points=list(v.get("corrected_points") or []),
                        source_date=str(v.get("source_date") or source_date),
                    )
                    if res.get("ok") and not res.get("skipped"):
                        patched_any = True
                        embedded_into.append(str(target_note))
                        logging.info("vlm-ingest embedded %s -> %s", embed_target, target_note)
                if patched_any:
                    written.append(str(target_note))
                    continue

            name = f"vlm-{stamp}-{_slug(topic_key)}.md"
            rel = f"Raw/_machine/vlm-inbox/{name}"

            sections: list[str] = [
                f"# {title}",
                "",
                "> [!abstract] Сводка VLM + Валидация",
                f"> - Первичная VLM: `{chosen}` · Валидатор: `{first_val.get('validator_model')}`",
                f"> - Семейство: `{family}` · Сгруппировано скриншотов: `{len(items)}`",
                f"> - source_date: `{source_date}`",
            ]
            if first_val.get("summary"):
                sections.append(f"> - **Суть**: {first_val['summary']}")
            sections.append("")

            for idx, it in enumerate(items, start=1):
                img_p = it["img"]
                v = it["validation"]
                embed_target = f"Raw/скрины/{img_p.name}"
                sections.append(f"## Скриншот {idx}: {img_p.name}")
                sections.append("")
                sections.append(f"- source_image: `{embed_target}`")
                sections.append(f"![[{embed_target}|600]]")
                sections.append("")
                if v.get("summary"):
                    sections.append(f"**Резюме валидатора (`{v.get('validator_model')}`)**: {v['summary']}")
                    sections.append("")
                if v.get("corrected_points"):
                    sections.append("### Ключевые факты")
                    for pt in v["corrected_points"]:
                        sections.append(f"- {pt}")
                    sections.append("")
                sections.append("### Детальное описание (`qwen-vl`)")
                sections.append(it["raw_text"].strip())
                sections.append("")

            md_raw = "\n".join(sections)
            md = ensure_frontmatter(
                md_raw,
                title=title,
                family=family,
                note_type="vlm-ingest",
                status="active",
                tags=[family.lower(), "vlm", "screenshot"],
                sources=[f"Raw/скрины/{it['img'].name}" for it in items],
                source_date=source_date,
                as_of=source_date,
                provenance="ai-inferred",
                priority="p2",
            )
            tool_obsidian_put(rel, md)
            written.append(rel)
            logging.info("vlm-ingest wrote %s (grouped %d images)", rel, len(items))

        return {
            "ok": not errors or bool(written),
            "model": chosen,
            "validator_model": vmodel if validate else None,
            "api": vision_api_base(),
            "written": written,
            "embedded_into": embedded_into,
            "rejected_noise": rejected,
            "errors": errors,
            "count": len(written),
            "images_processed": len(extracted_rows),
            "noise_count": len(rejected),
        }
    finally:
        lock.release()

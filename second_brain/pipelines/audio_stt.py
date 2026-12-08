"""Audio STT + filesystem ingest into Raw/inbox.

Backends:
- openai: POST /v1/audio/transcriptions (GigaAM OpenAI wrapper, Whisper, Qwen-ASR, …)
- gigaam: local https://github.com/salute-developers/GigaAM (`pip install` from that repo)

Model/lang/base: YAML models.stt + audio.* (override via LOCAL_STT_* / LOCAL_AUDIO_*).
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..gpu_lock import acquire_gpu
from ..tools import tool_obsidian_put

AUDIO_EXTS = {".ogg", ".oga", ".mp3", ".wav", ".m4a", ".webm", ".flac"}
RU_ASR_PROMPT = (
    "Распознай речь. Выведи ТОЛЬКО дословный текст говорящего на русском языке. "
    "Запрещено: перевод, английский, пояснения, кавычки."
)
_GIGAAM_MODEL = None
_GIGAAM_NAME: str | None = None
_GIGAAM_IDS = {
    "v4_rnnt",
    "v4_ctc",
    "v3_rnnt",
    "v3_ctc",
    "v3_e2e_rnnt",
    "v3_e2e_ctc",
    "v2_rnnt",
    "v2_ctc",
    "multilingual_v2_rnnt",
    "multilingual_ctc",
    "multilingual_large_ctc",
    "gigaam",
    "gigaam-v4",
    "gigaam-v3",
}


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def audio_api_base() -> str:
    return config.audio_api_base()


def audio_api_key() -> str:
    return config.audio_api_key()


def stt_model() -> str:
    return config.stt_model()


def _looks_like_gigaam(model: str) -> bool:
    mid = (model or "").strip().lower()
    if not mid:
        return False
    if mid in _GIGAAM_IDS or mid.startswith("gigaam"):
        return True
    if mid.startswith("v4_") or mid.startswith("v3_") or mid.startswith("multilingual"):
        return True
    return False


def _resolve_backend(model: str) -> str:
    backend = config.audio_backend()
    if backend != "auto":
        return backend
    if _looks_like_gigaam(model):
        try:
            import gigaam  # noqa: F401

            return "gigaam"
        except Exception:  # noqa: BLE001
            return "openai"
    return "openai"


def _gigaam_model_id(model: str) -> str:
    mid = (model or "").strip()
    aliases = {
        "gigaam": "v4_rnnt",
        "gigaam-v4": "v4_rnnt",
        "gigaam-v3": "v3_e2e_rnnt",
        "whisper-1": "v4_rnnt",
    }
    return aliases.get(mid.lower(), mid or "v4_rnnt")


def _extract_gigaam_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, dict):
        for key in ("e2e", "raw", "text"):
            val = result.get(key)
            if val is None:
                continue
            if isinstance(val, str) and val.strip():
                return val.strip()
            text = getattr(val, "text", None)
            if isinstance(text, str) and text.strip():
                return text.strip()
        return ""
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return text.strip()
    return str(result).strip()


def _stt_gigaam(path: Path, *, model: str) -> str:
    global _GIGAAM_MODEL, _GIGAAM_NAME
    import gigaam

    mid = _gigaam_model_id(model)
    if _GIGAAM_MODEL is None or _GIGAAM_NAME != mid:
        logging.info("loading GigaAM model=%s", mid)
        _GIGAAM_MODEL = gigaam.load_model(mid)
        _GIGAAM_NAME = mid
    result = _GIGAAM_MODEL.transcribe(str(path))
    text = _extract_gigaam_text(result)
    if not text and hasattr(_GIGAAM_MODEL, "transcribe_longform"):
        long_res = _GIGAAM_MODEL.transcribe_longform(str(path))
        if isinstance(long_res, dict):
            segs = []
            for head in ("e2e", "raw"):
                block = long_res.get(head)
                segments = getattr(block, "segments", None) if block is not None else None
                if segments:
                    segs = [getattr(s, "text", "") for s in segments]
                    break
            text = " ".join(s for s in segs if s).strip()
        else:
            text = _extract_gigaam_text(long_res)
    return _strip_stt_meta(text)


def inbox_dir(vault: Path) -> Path:
    path = Path(vault) / "Raw" / "inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def incoming_audio_dir(vault: Path) -> Path:
    path = Path(vault) / "Raw" / "incoming"
    path.mkdir(parents=True, exist_ok=True)
    return path


def incoming_audio_processed_dir(vault: Path) -> Path:
    path = incoming_audio_dir(vault) / "_processed"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _strip_stt_meta(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    qs = re.findall(r"[«\"']([^»\"']{4,})[»\"']", text)
    if qs:

        def score(s: str) -> tuple[int, int]:
            cyr = sum(1 for ch in s if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
            return (cyr, len(s))

        best = max(qs, key=score)
        if score(best)[0] >= 3:
            return best.strip()
    m = re.search(
        r"(?is)(?:transcribed as|translates to|following words|says|saying)\s*[:：]?\s*[«\"']?(.*)",
        text,
    )
    if m:
        return m.group(1).strip(" «»\"'")
    return text


def _cyr_ratio(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    cyr = sum(1 for ch in letters if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    return cyr / len(letters)


def _stt_once(path: Path, *, model: str, language: str, prompt: str) -> str:
    import urllib.request

    boundary = f"----stt{int(time.time() * 1000)}"
    raw = path.read_bytes()
    fields = [("model", model), ("temperature", "0")]
    if language and language.lower() not in {"auto", ""}:
        fields.append(("language", language))
    if prompt:
        fields.append(("prompt", prompt))
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + raw
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    req = urllib.request.Request(
        audio_api_base().rstrip("/") + "/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {audio_api_key()}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310
        import json

        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if isinstance(data, dict) and data.get("text") is not None:
        return _strip_stt_meta(str(data.get("text") or ""))
    raise RuntimeError(f"stt empty: {data!r}"[:500])


def transcribe_audio(
    path: Path,
    *,
    model: str | None = None,
    prompt: str = "",
    language: str | None = None,
) -> str:
    mid = (model or stt_model()).strip()
    lang = (language if language is not None else config.stt_language()).strip()
    backend = _resolve_backend(mid)
    if backend == "gigaam":
        text = _stt_gigaam(path, model=mid)
        if not text.strip():
            raise RuntimeError(f"gigaam stt empty model={_gigaam_model_id(mid)}")
        return text
    # OpenAI-compatible HTTP (GigaAM wrapper / Whisper / Qwen-ASR)
    asr_prompt = (prompt or config.stt_prompt() or "").strip()
    if not asr_prompt and not _looks_like_gigaam(mid):
        asr_prompt = RU_ASR_PROMPT
    text = _stt_once(path, model=mid, language=lang, prompt=asr_prompt)
    if _cyr_ratio(text) < 0.35 and (lang.lower() in {"ru", "russian", "рус"} or not lang):
        if _looks_like_gigaam(mid):
            return text
        retry_prompt = (
            "Это русская речь. Напиши дословно по-русски то, что сказано. "
            "Только кириллица и пунктуация. Никакого English."
        )
        text2 = _stt_once(path, model=mid, language="ru", prompt=retry_prompt)
        if _cyr_ratio(text2) >= _cyr_ratio(text):
            text = text2
    return text


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return directory / f"{stem}-{stamp}{suffix}"


def write_transcript_note(
    vault: Path,
    *,
    transcript: str,
    source_name: str,
    source_kind: str = "audio",
) -> tuple[str, Path]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = inbox_dir(vault)
    md_name = f"audio-{stamp}.md"
    md_rel = f"Raw/inbox/{md_name}"
    body = (
        f"# Audio transcript\n"
        f"- source: {source_kind}\n"
        f"- source_file: {source_name}\n"
        f"- ingested_at: {now_utc()}\n"
        f"- stt_model: `{stt_model()}`\n\n"
        f"{transcript.strip()}\n"
    )
    path = out_dir / md_name
    tool_obsidian_put(md_rel, body)
    return md_rel, path


def ingest_audio_file(vault: Path, path: Path, *, move_processed: bool = True) -> dict[str, Any]:
    """Transcribe one audio file → Raw/inbox/*.md; optionally move source to incoming/_processed."""
    path = Path(path)
    if path.suffix.lower() not in AUDIO_EXTS:
        return {"ok": False, "error": f"unsupported_ext:{path.suffix}"}
    lock = acquire_gpu(vault, "audio-stt")
    try:
        transcript = transcribe_audio(path)
        if not transcript.strip():
            return {"ok": False, "error": "stt_empty", "source": path.name}
        md_rel, md_path = write_transcript_note(
            vault,
            transcript=transcript,
            source_name=path.name,
            source_kind="incoming-audio",
        )
        moved = None
        if move_processed:
            dest = _unique_path(incoming_audio_processed_dir(vault), path.stem, path.suffix)
            shutil.move(str(path), str(dest))
            moved = str(dest)
        return {
            "ok": True,
            "md": md_rel,
            "md_path": str(md_path),
            "transcript_chars": len(transcript),
            "moved": moved,
            "stt_model": stt_model(),
        }
    except Exception as exc:  # noqa: BLE001
        logging.exception("audio ingest failed for %s", path)
        return {"ok": False, "error": str(exc), "source": path.name}
    finally:
        lock.release()


def run_audio_ingest(vault: Path) -> dict[str, Any]:
    """One-shot: convert audio sitting in Raw/incoming/ into Raw/inbox markdown."""
    root = Path(vault)
    src = incoming_audio_dir(root)
    processed = incoming_audio_processed_dir(root)
    converted = 0
    errors: list[str] = []
    outputs: list[str] = []
    for candidate in sorted(src.iterdir()):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            candidate.resolve().relative_to(processed.resolve())
            continue
        except ValueError:
            pass
        out = ingest_audio_file(root, candidate, move_processed=True)
        if out.get("ok"):
            converted += 1
            outputs.append(str(out.get("md") or ""))
        else:
            errors.append(f"{candidate.name}: {out.get('error')}")
    return {
        "ok": len(errors) == 0,
        "converted": converted,
        "outputs": outputs,
        "errors": errors,
        "incoming_dir": str(src),
        "stt_model": stt_model(),
        "audio_api": audio_api_base(),
    }


def run_audio_loop(
    vault: Path,
    *,
    sleep_seconds: int = 5,
    once: bool = False,
) -> dict[str, Any]:
    """Poll Raw/incoming for audio files and ingest them."""
    cycles = 0
    total = 0
    logging.info(
        "audio loop start stt=%s api=%s sleep=%ss",
        stt_model(),
        audio_api_base(),
        sleep_seconds,
    )
    while True:
        out = run_audio_ingest(vault)
        cycles += 1
        n = int(out.get("converted") or 0)
        total += n
        if n or out.get("errors"):
            logging.info(
                "audio cycle=%s converted=%s errors=%s",
                cycles,
                n,
                len(out.get("errors") or []),
            )
        if once:
            return {"ok": out.get("ok", True), "cycles": cycles, "total": total, **out}
        time.sleep(max(1, int(sleep_seconds)))

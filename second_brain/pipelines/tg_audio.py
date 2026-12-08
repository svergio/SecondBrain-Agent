"""Telegram bot: draft buffer + buttons, /ask vault query.

Env: TELEGRAM_BOT_TOKEN, LOCAL_AUDIO_*, LOCAL_STT_MODEL, OMLX_* (MainW /ask)
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..gpu_lock import acquire_gpu

AUDIO_EXTS = {".ogg", ".oga", ".mp3", ".wav", ".m4a", ".webm", ".flac"}
DEFAULT_STT = "Qwen3-ASR-1.7B-8bit"
HELP_TEXT = (
    "Черновик: отправь несколько текстов или голосовых — бот ответит reply с кнопками.\n"
    "Создать заметку — один файл в Raw/inbox/.\n"
    "Спросить vault — RAG + Obsidian (brilliance на MainW).\n"
    "Быстрый вопрос: /ask текст или голос с подписью /ask."
)
_ASK_CMD = re.compile(r"(?is)^/ask(?:@\w+)?(?:\s+(.+))?$")
_CB_CREATE = "c:create"
_CB_ASK = "c:ask"
_CB_RESET = "c:reset"


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def audio_api_base() -> str:
    base = (
        config.env("LOCAL_AUDIO_BASE_URL")
        or config.env("LOCAL_VLM_BASE_URL")
        or config.api_base()
        or "http://127.0.0.1:8000/v1"
    )
    base = base.replace("host.docker.internal", "127.0.0.1").rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def audio_api_key() -> str:
    return (
        config.env("LOCAL_AUDIO_API_KEY")
        or config.env("LOCAL_VLM_API_KEY")
        or config.api_key()
        or "local"
    )


def stt_model() -> str:
    return config.env("LOCAL_STT_MODEL") or DEFAULT_STT


def inbox_dir(vault: Path) -> Path:
    path = vault / "Raw" / "inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_path(vault: Path) -> Path:
    return inbox_dir(vault) / "tg-bot-offset.json"


def draft_path(vault: Path, chat_id: int) -> Path:
    return inbox_dir(vault) / f"tg-draft-{chat_id}.json"


def _tg_token() -> str:
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or config.env("TELEGRAM_BOT_TOKEN") or "").strip()


def _tg_api(method: str) -> str:
    return f"https://api.telegram.org/bot{_tg_token()}/{method}"


def _http_json(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: int = 120) -> Any:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        return json.loads(raw)


def _tg_post(method: str, payload: dict[str, Any], *, timeout: int = 120) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    data = _http_json(
        _tg_api(method),
        data=body,
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    if not data.get("ok"):
        raise RuntimeError(f"tg {method}: {data}")
    return data


def tg_get_updates(offset: int = 0, timeout: int = 25) -> list[dict[str, Any]]:
    q = urllib.parse.urlencode(
        {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
    )
    data = _http_json(f"{_tg_api('getUpdates')}?{q}", timeout=timeout + 10)
    if not data.get("ok"):
        raise RuntimeError(f"tg getUpdates: {data}")
    return list(data.get("result") or [])


def tg_send_chat_action(chat_id: int, action: str = "typing") -> None:
    try:
        _tg_post("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=15)
    except Exception:  # noqa: BLE001
        pass


def draft_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Создать заметку", "callback_data": _CB_CREATE},
                {"text": "Спросить vault", "callback_data": _CB_ASK},
            ],
            [{"text": "Сброс", "callback_data": _CB_RESET}],
        ]
    }


def tg_send_message(
    chat_id: int,
    text: str,
    *,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = None,
    reply_markup: dict[str, Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text[:4096]}
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _tg_post("sendMessage", payload, timeout=timeout)


def tg_edit_message_text(
    chat_id: int,
    message_id: int,
    text: str,
    *,
    parse_mode: str | None = "HTML",
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text[:4096],
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return _tg_post("editMessageText", payload, timeout=60)


def tg_answer_callback_query(callback_query_id: str, *, text: str = "") -> None:
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:200]
    _tg_post("answerCallbackQuery", payload, timeout=15)


def tg_download_file(file_id: str, dest: Path) -> Path:
    meta = _http_json(f"{_tg_api('getFile')}?{urllib.parse.urlencode({'file_id': file_id})}", timeout=30)
    if not meta.get("ok"):
        raise RuntimeError(f"tg getFile: {meta}")
    path = (meta.get("result") or {}).get("file_path")
    if not path:
        raise RuntimeError("tg getFile missing file_path")
    url = f"https://api.telegram.org/file/bot{_tg_token()}/{path}"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
        dest.write_bytes(resp.read())
    return dest


RU_ASR_PROMPT = (
    "Распознай речь. Выведи ТОЛЬКО дословный текст говорящего на русском языке. "
    "Запрещено: перевод, английский, пояснения, кавычки."
)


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
    lang = (language if language is not None else (config.env("LOCAL_STT_LANG") or "ru")).strip()
    asr_prompt = (prompt or config.env("LOCAL_STT_PROMPT") or RU_ASR_PROMPT).strip()
    text = _stt_once(path, model=mid, language=lang, prompt=asr_prompt)
    if _cyr_ratio(text) < 0.35 and (lang.lower() in {"ru", "russian", "рус"} or not lang):
        retry_prompt = (
            "Это русская речь. Напиши дословно по-русски то, что сказано. "
            "Только кириллица и пунктуация. Никакого English."
        )
        text2 = _stt_once(path, model=mid, language="ru", prompt=retry_prompt)
        if _cyr_ratio(text2) >= _cyr_ratio(text):
            text = text2
    return text


def _extract_audio_ref(message: dict[str, Any]) -> tuple[str, str] | None:
    for key in ("voice", "audio", "video_note"):
        block = message.get(key)
        if isinstance(block, dict) and block.get("file_id"):
            return str(block["file_id"]), key
    doc = message.get("document")
    if isinstance(doc, dict):
        name = str(doc.get("file_name") or "")
        mime = str(doc.get("mime_type") or "")
        if Path(name).suffix.lower() in AUDIO_EXTS or mime.startswith("audio/"):
            if doc.get("file_id"):
                return str(doc["file_id"]), "document"
    return None


def _caption_ask(caption: str | None) -> bool:
    if not caption:
        return False
    return bool(re.match(r"(?is)^/ask(?:@\w+)?(?:\s|$)", caption.strip()))


def _parse_ask_from_caption(caption: str) -> str:
    m = _ASK_CMD.match(caption.strip())
    if m and m.group(1):
        return m.group(1).strip()
    return ""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _preview(text: str, limit: int = 280) -> str:
    t = text.strip().replace("\n", " ")
    if len(t) <= limit:
        return t
    return t[: limit - 1] + "…"


def _h(text: str) -> str:
    return html.escape(text or "", quote=False)


def _path_in_answer(path: str, answer: str) -> bool:
    p = path.strip()
    if not p:
        return True
    base = Path(p).name
    return p in answer or base in answer


def format_ask_html(answer: str, paths: list[str]) -> str:
    body = _h(answer.strip())
    extra = [p for p in paths if not _path_in_answer(p, answer)][:12]
    parts = [f"<b>Ответ по vault</b>\n\n{body}"]
    if extra:
        src = "\n".join(f"• <code>{_h(p)}</code>" for p in extra)
        parts.append(f"\n\n<b>Источники</b>\n{src}")
    text = "".join(parts)
    if len(text) <= 4000:
        return text
    cut = body[:3200] + "…"
    return f"<b>Ответ по vault</b>\n\n{cut}"


def load_draft(vault: Path, chat_id: int) -> dict[str, Any]:
    path = draft_path(vault, chat_id)
    if not path.exists():
        return {"items": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("items"), list):
            return {"items": []}
        return data
    except Exception:  # noqa: BLE001
        return {"items": []}


def save_draft(vault: Path, chat_id: int, data: dict[str, Any]) -> None:
    data["updated_at"] = now_utc()
    draft_path(vault, chat_id).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_draft(vault: Path, chat_id: int) -> None:
    path = draft_path(vault, chat_id)
    if path.exists():
        path.unlink()


def draft_add_item(
    vault: Path,
    chat_id: int,
    *,
    kind: str,
    text: str,
    audio: str | None = None,
    msg_id: int | None = None,
) -> dict[str, Any]:
    data = load_draft(vault, chat_id)
    data["items"].append(
        {
            "kind": kind,
            "text": text.strip(),
            "audio": audio,
            "msg_id": msg_id,
            "at": now_utc(),
        }
    )
    save_draft(vault, chat_id, data)
    return data


def draft_question(data: dict[str, Any]) -> str:
    parts = [str(it.get("text") or "").strip() for it in data.get("items") or []]
    parts = [p for p in parts if p]
    return "\n\n".join(parts)


def draft_ack_text(data: dict[str, Any], last: str) -> str:
    n = len(data.get("items") or [])
    word = _fragment_word(n)
    return f"В черновике {n} {word}\n\nПоследнее:\n{_preview(last, 350)}"


def _fragment_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "фрагмент"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "фрагмента"
    return "фрагментов"


def flush_draft_to_file(vault: Path, chat_id: int, data: dict[str, Any]) -> tuple[str, Path]:
    stamp = _stamp()
    out_dir = inbox_dir(vault)
    md_name = f"tg-{stamp}.md"
    md_rel = f"Raw/inbox/{md_name}"
    items = data.get("items") or []
    lines = [
        f"# Telegram inbox — bundle\n",
        f"- source: telegram\n",
        f"- ingested_at: {now_utc()}\n",
        f"- chat_id: `{chat_id}`\n",
        f"- fragments: {len(items)}\n",
    ]
    for i, it in enumerate(items, 1):
        kind = it.get("kind") or "text"
        lines.append(f"\n## Фрагмент {i} ({kind})\n")
        if it.get("audio"):
            lines.append(f"- audio: `{it['audio']}`\n")
        if kind != "text":
            lines.append(f"- stt_model: `{stt_model()}`\n\n")
        lines.append(f"{it.get('text', '').strip()}\n")
    path = out_dir / md_name
    body = "".join(lines)
    path.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")
    return md_rel, path


def send_draft_ack(
    chat_id: int,
    data: dict[str, Any],
    last_text: str,
    *,
    reply_to_message_id: int,
) -> None:
    tg_send_message(
        chat_id,
        draft_ack_text(data, last_text),
        reply_to_message_id=reply_to_message_id,
        reply_markup=draft_keyboard(),
    )


def add_text_to_draft(vault: Path, chat_id: int, text: str, message_id: int) -> dict[str, Any]:
    data = draft_add_item(vault, chat_id, kind="text", text=text, msg_id=message_id)
    send_draft_ack(chat_id, data, text, reply_to_message_id=message_id)
    return {"ok": True, "mode": "draft", "count": len(data["items"])}


def add_voice_to_draft(vault: Path, message: dict[str, Any]) -> dict[str, Any]:
    chat_id = int((message.get("chat") or {}).get("id"))
    msg_id = int(message.get("message_id") or 0)
    ref = _extract_audio_ref(message)
    if not ref:
        return {"ok": False, "skipped": True, "reason": "no_audio"}
    file_id, kind = ref
    stamp = _stamp()
    out_dir = inbox_dir(vault)
    audio_path = out_dir / f"tg-{stamp}-{kind}.ogg"
    tg_send_chat_action(chat_id, "typing")
    lock = acquire_gpu(vault, "tg-audio")
    try:
        tg_download_file(file_id, audio_path)
        transcript = transcribe_audio(audio_path)
        if not transcript.strip():
            tg_send_message(
                chat_id,
                "Не удалось распознать речь. Попробуй ещё раз.",
                reply_to_message_id=msg_id or None,
            )
            return {"ok": False, "error": "stt_empty"}
        data = draft_add_item(
            vault,
            chat_id,
            kind=kind,
            text=transcript,
            audio=audio_path.name,
            msg_id=msg_id,
        )
        text = f"Распознано и добавлено в черновик.\n\n{draft_ack_text(data, transcript)}"
        tg_send_message(
            chat_id,
            text,
            reply_to_message_id=msg_id,
            reply_markup=draft_keyboard(),
        )
        return {"ok": True, "mode": "draft", "transcript": transcript}
    finally:
        lock.release()


def run_ask_with_reply(
    vault: Path,
    chat_id: int,
    question: str,
    *,
    reply_to_message_id: int | None,
    model: str = "",
) -> dict[str, Any]:
    question = (question or "").strip()
    if not question:
        tg_send_message(
            chat_id,
            "Напиши вопрос после /ask или нажми «Спросить vault» когда в черновике есть текст.",
            reply_to_message_id=reply_to_message_id,
            reply_markup=draft_keyboard(),
        )
        return {"ok": False, "error": "empty_question"}
    from .query import run_query

    tg_send_chat_action(chat_id, "typing")
    status = tg_send_message(
        chat_id,
        "Ищу в vault…",
        reply_to_message_id=reply_to_message_id,
    )
    status_mid = int((status.get("result") or {}).get("message_id") or 0)
    try:
        result = run_query(vault, question, model=model or config.default_model(), web=False)
    except Exception as exc:  # noqa: BLE001
        logging.exception("tg /ask failed")
        if status_mid:
            try:
                tg_edit_message_text(chat_id, status_mid, f"Ошибка: {_h(str(exc))}", parse_mode="HTML")
            except Exception:  # noqa: BLE001
                tg_send_message(chat_id, f"Ошибка: {exc}", reply_to_message_id=reply_to_message_id)
        return {"ok": False, "error": str(exc)}
    answer = str(result.get("answer") or result.get("error") or "нет ответа")
    paths = list(result.get("paths") or [])
    html_out = format_ask_html(answer, paths)
    if status_mid:
        try:
            tg_edit_message_text(chat_id, status_mid, html_out, parse_mode="HTML")
        except Exception:  # noqa: BLE001
            tg_send_message(chat_id, answer[:4000], reply_to_message_id=reply_to_message_id)
    else:
        tg_send_message(chat_id, answer[:4000], reply_to_message_id=reply_to_message_id)
    return {"ok": bool(result.get("ok", True)), "mode": "ask", "answer": answer, "paths": paths}


def ask_from_voice(vault: Path, message: dict[str, Any], *, model: str = "") -> dict[str, Any]:
    chat_id = int((message.get("chat") or {}).get("id"))
    msg_id = int(message.get("message_id") or 0)
    caption = str(message.get("caption") or "").strip()
    inline_q = _parse_ask_from_caption(caption)
    ref = _extract_audio_ref(message)
    if not ref:
        return run_ask_with_reply(vault, chat_id, inline_q, reply_to_message_id=msg_id, model=model)
    file_id, kind = ref
    stamp = _stamp()
    out_dir = inbox_dir(vault)
    audio_path = out_dir / f"tg-{stamp}-{kind}.ogg"
    tg_send_chat_action(chat_id, "typing")
    lock = acquire_gpu(vault, "tg-audio")
    try:
        tg_download_file(file_id, audio_path)
        question = inline_q or transcribe_audio(audio_path)
        if not question.strip():
            tg_send_message(chat_id, "Не удалось распознать вопрос в голосовом.", reply_to_message_id=msg_id)
            return {"ok": False, "error": "stt_empty"}
    finally:
        lock.release()
    return run_ask_with_reply(vault, chat_id, question, reply_to_message_id=msg_id, model=model)


def handle_callback(vault: Path, cq: dict[str, Any], *, model: str = "") -> dict[str, Any]:
    data_s = str(cq.get("data") or "")
    msg = cq.get("message") or {}
    chat_id = int((msg.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id") or 0)
    cq_id = str(cq.get("id") or "")
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    user_anchor = int(reply_to) if reply_to else int(msg.get("message_id") or 0)

    if data_s == _CB_RESET:
        clear_draft(vault, chat_id)
        tg_answer_callback_query(cq_id, text="Черновик сброшен")
        try:
            tg_edit_message_text(
                chat_id,
                int(msg.get("message_id") or 0),
                "Черновик сброшен. Пришли текст или голос для новой заметки.",
                parse_mode=None,
                reply_markup={"inline_keyboard": []},
            )
        except Exception:  # noqa: BLE001
            tg_send_message(chat_id, "Черновик сброшен.", reply_to_message_id=user_anchor or None)
        return {"ok": True, "mode": "reset"}

    draft = load_draft(vault, chat_id)
    items = draft.get("items") or []

    if data_s == _CB_CREATE:
        if not items:
            tg_answer_callback_query(cq_id, text="Черновик пуст")
            tg_send_message(chat_id, "Черновик пуст — сначала пришли текст или голос.", reply_to_message_id=user_anchor)
            return {"ok": False, "error": "empty_draft"}
        tg_answer_callback_query(cq_id, text="Сохраняю…")
        md_rel, _ = flush_draft_to_file(vault, chat_id, draft)
        clear_draft(vault, chat_id)
        tg_send_message(
            chat_id,
            f"Записал <code>{_h(md_rel)}</code>\n\nФрагментов: {len(items)}",
            reply_to_message_id=user_anchor,
            parse_mode="HTML",
        )
        try:
            tg_edit_message_text(
                chat_id,
                int(msg.get("message_id") or 0),
                f"Сохранено в <code>{_h(md_rel)}</code>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": []},
            )
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "mode": "created", "md": md_rel}

    if data_s == _CB_ASK:
        q = draft_question(draft)
        if not q:
            tg_answer_callback_query(cq_id, text="Черновик пуст")
            tg_send_message(chat_id, "Нет текста для вопроса.", reply_to_message_id=user_anchor)
            return {"ok": False, "error": "empty_draft"}
        tg_answer_callback_query(cq_id, text="Ищу…")
        return run_ask_with_reply(vault, chat_id, q, reply_to_message_id=user_anchor, model=model)

    tg_answer_callback_query(cq_id)
    return {"ok": False, "error": "unknown_callback"}


def handle_message(vault: Path, message: dict[str, Any], *, model: str = "") -> dict[str, Any] | None:
    chat = message.get("chat") or {}
    chat_id = int(chat.get("id"))
    msg_id = int(message.get("message_id") or 0)
    text = str(message.get("text") or "").strip()
    caption = str(message.get("caption") or "").strip()

    if text in {"/start", "/help"}:
        tg_send_message(
            chat_id,
            HELP_TEXT,
            reply_markup=draft_keyboard(),
        )
        return {"ok": True, "mode": "help"}

    if text:
        m_ask = _ASK_CMD.match(text)
        if m_ask:
            q = (m_ask.group(1) or "").strip()
            if not q:
                tg_send_message(
                    chat_id,
                    "Напиши вопрос после /ask или наполни черновик и нажми «Спросить vault».",
                    reply_markup=draft_keyboard(),
                )
                return {"ok": False, "error": "empty_ask"}
            return run_ask_with_reply(vault, chat_id, q, reply_to_message_id=msg_id, model=model)
        if text.startswith("/"):
            return None
        return add_text_to_draft(vault, chat_id, text, msg_id)

    if _extract_audio_ref(message):
        if _caption_ask(caption):
            return ask_from_voice(vault, message, model=model)
        return add_voice_to_draft(vault, message)

    return None


def run_tg_audio_once(vault: Path, *, model: str = "") -> dict[str, Any]:
    if not _tg_token():
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN missing"}
    spath = state_path(vault)
    offset = 0
    if spath.exists():
        try:
            offset = int(json.loads(spath.read_text(encoding="utf-8")).get("offset") or 0)
        except Exception:  # noqa: BLE001
            offset = 0
    updates = tg_get_updates(offset=offset, timeout=5)
    handled: list[dict[str, Any]] = []
    for upd in updates:
        uid = int(upd.get("update_id") or 0) + 1
        offset = max(offset, uid)
        try:
            if upd.get("callback_query"):
                out = handle_callback(vault, upd["callback_query"], model=model)
                handled.append(out)
                continue
            msg = upd.get("message") or {}
            if not msg:
                continue
            out = handle_message(vault, msg, model=model)
            if out is not None:
                handled.append(out)
        except Exception as exc:  # noqa: BLE001
            logging.exception("tg bot handle failed")
            cq = upd.get("callback_query")
            msg = upd.get("message") or {}
            chat_id = 0
            reply_to = None
            if cq:
                chat_id = int(((cq.get("message") or {}).get("chat") or {}).get("id") or 0)
                tg_answer_callback_query(str(cq.get("id") or ""), text="Ошибка")
            else:
                chat_id = int((msg.get("chat") or {}).get("id") or 0)
                reply_to = int(msg.get("message_id") or 0)
            if chat_id:
                tg_send_message(chat_id, f"Ошибка: {exc}", reply_to_message_id=reply_to)
            handled.append({"ok": False, "error": str(exc)})
    spath.write_text(json.dumps({"offset": offset, "updated_at": now_utc()}), encoding="utf-8")
    return {"ok": True, "handled": handled, "count": len(handled), "offset": offset}


def run_tg_audio_loop(
    vault: Path,
    *,
    model: str = "",
    sleep_seconds: int = 2,
) -> dict[str, Any]:
    cycles = 0
    total = 0
    logging.info("tg bot loop start stt=%s", stt_model())
    while True:
        out = run_tg_audio_once(vault, model=model)
        cycles += 1
        total += int(out.get("count") or 0)
        if out.get("count"):
            logging.info("tg bot cycle=%s handled=%s", cycles, out.get("count"))
        time.sleep(max(1, sleep_seconds))
    return {"ok": True, "cycles": cycles, "total": total}
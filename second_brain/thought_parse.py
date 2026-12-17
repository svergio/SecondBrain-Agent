"""Split a chat export into turns without dropping text."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

FENCE_RE = re.compile(r"```md\s*\n(.*?)```", re.DOTALL)
GROK_RENDER_RE = re.compile(r"<grok:render\b[^>]*>.*?</grok:render>", re.DOTALL | re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")
CODE_RE = re.compile(r"```([^\n]*)\n(.*?)```", re.DOTALL)
CODE_OMIT_RE = re.compile(r"```([^\n]*)\n(.*?)```", re.DOTALL)
TOOL_LINE_RE = re.compile(r"^\[tool:[^\]]+\]\s*$", re.MULTILINE | re.IGNORECASE)
TOOL_ONLY_RE = re.compile(
    r"^(?:\s*\[tool:[^\]]+\]\s*)+$",
    re.IGNORECASE | re.DOTALL,
)
NOISE_RE = re.compile(
    r"^(ок|окей|ok|okay|да|нет|yes|no|продолжай|continue|go on|дальше)[.!?\s]*$",
    re.IGNORECASE,
)


def strip_grok_render(text: str) -> str:
    return GROK_RENDER_RE.sub("", text or "")


def extract_urls(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.findall(text or ""):
        url = match.rstrip(".,;:")
        if url.endswith("/") and url.count("/") > 3:
            url = url[:-1]
        if url not in seen:
            seen.add(url)
            found.append(url)
    return found


def extract_code_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    for _lang, body in CODE_RE.findall(text or ""):
        cleaned = body.strip("\n")
        if cleaned.strip():
            blocks.append(cleaned)
    return blocks


def collapse_code_fences(text: str, *, mode: str = "omit") -> str:
    """Replace fenced code with a one-line stub (Cursor knowledge distill)."""

    def _repl(match: re.Match[str]) -> str:
        if mode == "keep":
            return match.group(0)
        lang = (match.group(1) or "").strip() or "text"
        body = match.group(2) or ""
        n = len(body.splitlines())
        return f"[code omitted: lang={lang}, {n} lines]"

    return CODE_OMIT_RE.sub(_repl, text or "")


def is_tool_only_turn(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    # Cursor dumps often are only [tool:Foo] lines (optionally repeated).
    without_tools = TOOL_LINE_RE.sub("", cleaned).strip()
    if not without_tools:
        return True
    if TOOL_ONLY_RE.match(cleaned):
        return True
    return False


def extract_sys_meta(raw: str) -> dict[str, str]:
    """Parse first ```md sys …``` fence into a flat key→value map."""
    meta: dict[str, str] = {}
    match = FENCE_RE.search(raw or "")
    if not match:
        return meta
    inner = match.group(1).strip()
    lines = inner.splitlines()
    if not lines:
        return meta
    header = lines[0].strip().lower()
    if header not in ("sys", "system"):
        return meta
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key:
            meta[key] = val
    return meta


_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_COMPACT_TS_RE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})T\d{6}Z?(?!\d)")
_FILENAME_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-_](\d{2})[-_](\d{2})(?!\d)")


def _normalize_iso_date(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = _ISO_DATE_RE.search(text)
    if m:
        candidate = m.group(1)
        try:
            dt.date.fromisoformat(candidate)
            return candidate
        except ValueError:
            pass
    compact = _COMPACT_TS_RE.search(text)
    if not compact:
        digits = re.sub(r"[^0-9TZ]", "", text.upper())
        compact = _COMPACT_TS_RE.search(digits)
    if compact:
        try:
            return dt.date(int(compact.group(1)), int(compact.group(2)), int(compact.group(3))).isoformat()
        except ValueError:
            return None
    cleaned = text.replace("Z", "+0000")
    for fmt, slice_n in (
        ("%Y-%m-%dT%H:%M:%S%z", 24),
        ("%Y-%m-%dT%H:%M:%S", 19),
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y/%m/%d", 10),
    ):
        try:
            return dt.datetime.strptime(cleaned[:slice_n], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def extract_source_date(
    *,
    meta: dict[str, str] | None = None,
    path: str | Path | None = None,
    raw_text: str | None = None,
) -> str | None:
    """Resolve source_date: sys meta → filename → file mtime.

    Priority: meta chat_mtime / exported → date in filename → path.stat().st_mtime.
    """
    info = dict(meta or {})
    if raw_text and not info:
        info = extract_sys_meta(raw_text)
    for key in ("chat_mtime", "exported", "source_date", "created"):
        val = info.get(key) or ""
        iso = _normalize_iso_date(val)
        if iso:
            return iso

    p: Path | None = Path(path) if path else None
    if p is not None:
        name = p.name
        for rx in (_FILENAME_DATE_RE, _COMPACT_TS_RE):
            m = rx.search(name)
            if m:
                try:
                    return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
                except ValueError:
                    pass
        try:
            if p.is_file():
                return dt.datetime.fromtimestamp(p.stat().st_mtime, tz=dt.timezone.utc).date().isoformat()
        except OSError:
            pass
    return None


def rebuild_export_markdown(meta: dict[str, str], turns: list[dict[str, Any]]) -> str:
    """Serialize cleaned turns back to the chat-export fence format."""
    parts: list[str] = []
    if meta:
        sys_lines = ["sys"]
        preferred = (
            "platform",
            "url",
            "workspace",
            "title",
            "exported",
            "chat_mtime",
            "chat_id",
            "model",
            "source",
            "user_name",
            "user_handle",
            "user_email",
        )
        seen: set[str] = set()
        for key in preferred:
            if key in meta:
                sys_lines.append(f"{key}: {meta[key]}")
                seen.add(key)
        for key, val in meta.items():
            if key not in seen:
                sys_lines.append(f"{key}: {val}")
        parts.append("```md\n" + "\n".join(sys_lines) + "\n```")
    for turn in turns:
        role = str(turn.get("role") or "")
        header = str(turn.get("header") or "").strip()
        body = str(turn.get("text_clean") or turn.get("text") or "").strip()
        if not body and role != "user":
            continue
        if not header:
            if role == "user":
                header = "user:"
            elif role == "assistant":
                header = "assistant:"
            elif role == "sources":
                header = "sources:"
            else:
                header = role or "document:"
        parts.append(f"```md\n{header}\n```\n\n{body}")
    return "\n\n".join(parts).rstrip() + "\n"


def _role(header: str) -> str | None:
    h = (header or "").strip().lower()
    if not h:
        return None
    if h == "sys" or h.startswith("sys\n") or h == "system":
        return "meta"
    if h.startswith("user"):
        return "user"
    if h == "sources" or h.startswith("sources"):
        return "sources"
    if h.startswith(
        (
            "grok",
            "assistant",
            "chatgpt",
            "claude",
            "cursor",
            "perplexity",
            "copilot",
            "deepseek",
            "qwen",
            "gemini",
            "bonsai",
            "inkling",
            "vibecoding",
            "local-",
            "model",
            "bot",
        )
    ):
        return "assistant"
    if h.endswith(":") and len(h) <= 64 and " " not in h[:-1]:
        return "assistant"
    return None


def _user_hint(text: str, substantive_index: int) -> str:
    stripped = text.strip()
    if NOISE_RE.match(stripped):
        return "noise"
    if re.search(r"(?i)^(не\b|только\b|без\b|не надо|don'?t\b|do not\b)", stripped):
        return "constraint"
    if re.search(r"(?i)\b(берём|берем|выбираю|давай так)\b", stripped):
        return "decision"
    if re.search(r"(?i)(/users/|у меня\b|уже стоит|already\b)", stripped):
        return "fact"
    if substantive_index == 0:
        return "goal"
    return "followup"


def _assistant_hint(text: str) -> str:
    if "```" in text:
        return "procedure"
    if re.search(r"(?i)(\bвариант\s+[a-zа-я]\b|\bvs\.?\b|сравнен)", text):
        return "comparison"
    return "claim"


def parse_export(text: str) -> dict[str, Any]:
    """Return turns, urls, and code blocks. Full bodies are kept."""
    raw = text or ""
    matches = list(FENCE_RE.finditer(raw))
    turns: list[dict[str, Any]] = []
    if not matches:
        body = raw.strip()
        turns.append(
            {
                "role": "document",
                "hint": "claim",
                "header": "",
                "text": body,
                "text_clean": strip_grok_render(body).strip(),
            }
        )
    else:
        for i, match in enumerate(matches):
            inner = match.group(1).strip()
            lines = inner.splitlines()
            header = lines[0].strip() if lines else ""
            role = _role(header) or _role(inner.split("\n", 1)[0])
            if role is None:
                continue
            if len(lines) > 1:
                body = "\n".join(lines[1:]).strip()
            else:
                nxt = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
                body = raw[match.end() : nxt].strip()
            if role == "meta":
                continue
            turns.append(
                {
                    "role": role,
                    "hint": "",
                    "header": header,
                    "text": body,
                    "text_clean": strip_grok_render(body).strip(),
                }
            )

    substantive = 0
    assistant_indexes = [i for i, t in enumerate(turns) if t["role"] == "assistant"]
    last_assistant = assistant_indexes[-1] if assistant_indexes else None
    for i, turn in enumerate(turns):
        if turn["role"] == "user":
            hint = _user_hint(turn["text_clean"], substantive)
            if hint != "noise":
                substantive += 1
            turn["hint"] = hint
        elif turn["role"] == "assistant":
            turn["hint"] = _assistant_hint(turn["text_clean"])
            turn["later_may_supersede"] = last_assistant is not None and i != last_assistant
        elif turn["role"] == "sources":
            turn["hint"] = "sources"
        else:
            turn["hint"] = turn["hint"] or "claim"

    urls: list[str] = []
    seen: set[str] = set()
    code_blocks: list[str] = []
    for turn in turns:
        if turn["role"] == "sources":
            blob = turn["text"]
        else:
            blob = turn["text_clean"]
            code_blocks.extend(extract_code_blocks(blob))
        for url in extract_urls(blob):
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return {"turns": turns, "urls": urls, "code_blocks": code_blocks}

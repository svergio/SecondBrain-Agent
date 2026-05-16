from __future__ import annotations

import json
import re
from typing import Any


JSON_FENCE_PATTERN = re.compile(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", re.DOTALL | re.IGNORECASE)
INVALID_JSON_BACKSLASH_PATTERN = re.compile(r"\\(?![\"\\/bfnrtu])")
INVALID_CONTROL_CHARS_PATTERN = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")
TRAILING_COMMA_PATTERN = re.compile(r",\s*([}\]])")
JSON_STRING_FIELD_TEMPLATE = r'"{field}"\s*:\s*"((?:\\.|[^"\\])*)"'
JSON_LIST_FIELD_TEMPLATE = r'"{field}"\s*:\s*\[(.*?)\]'


def _strip_reasoning_blocks(text: str) -> str:
    names = (
        "think",
        "redacted_" + "reasoning",
        "thinking",
        "reasoning",
    )
    out = text
    for name in names:
        open_tag = f"<{name}>"
        close_tag = f"</{name}>"
        while True:
            start = out.lower().find(open_tag.lower())
            if start == -1:
                break
            end = out.lower().find(close_tag.lower(), start)
            if end == -1:
                out = out[:start] + out[start + len(open_tag) :]
                break
            end_close = end + len(close_tag)
            out = out[:start] + out[end_close:]
    return out


def _loads_json_object(candidate: str) -> dict[str, Any]:
    try:
        parsed = json.loads(candidate)
        return _coerce_parsed_object(parsed)
    except json.JSONDecodeError as original_error:
        repaired = INVALID_JSON_BACKSLASH_PATTERN.sub(r"\\\\", candidate)
        repaired = INVALID_CONTROL_CHARS_PATTERN.sub(lambda match: f"\\u{ord(match.group(0)):04x}", repaired)
        repaired = TRAILING_COMMA_PATTERN.sub(r"\1", repaired)
        try:
            parsed = json.loads(repaired)
            return _coerce_parsed_object(parsed)
        except json.JSONDecodeError:
            fallback = _build_fallback_object(repaired)
            if fallback is not None:
                return fallback
            raise original_error


def _coerce_parsed_object(parsed: Any) -> dict[str, Any]:
    if isinstance(parsed, dict):
        return parsed

    if isinstance(parsed, list):
        if parsed and all(isinstance(item, dict) for item in parsed):
            first = parsed[0]
            if any(key in first for key in ("title", "body_markdown", "slug")):
                return {"atomic_notes": parsed}
            return first
        return {"items": parsed}

    return {"value": parsed}


def _decode_json_string(raw_value: str) -> str:
    try:
        return json.loads(f"\"{raw_value}\"")
    except json.JSONDecodeError:
        return raw_value.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')


def _extract_string_field(candidate: str, field: str) -> str:
    pattern = re.compile(JSON_STRING_FIELD_TEMPLATE.format(field=re.escape(field)), re.DOTALL)
    match = pattern.search(candidate)
    if not match:
        return ""
    return _decode_json_string(match.group(1)).strip()


def _extract_list_field(candidate: str, field: str) -> list[str]:
    pattern = re.compile(JSON_LIST_FIELD_TEMPLATE.format(field=re.escape(field)), re.DOTALL)
    match = pattern.search(candidate)
    if not match:
        return []
    body = match.group(1)
    items = re.findall(r'"((?:\\.|[^"\\])*)"', body, re.DOTALL)
    return [item.strip() for item in (_decode_json_string(raw) for raw in items) if item.strip()]


def _build_fallback_object(candidate: str) -> dict[str, Any] | None:
    title = _extract_string_field(candidate, "title")
    slug = _extract_string_field(candidate, "slug")
    folder = _extract_string_field(candidate, "folder") or "System"
    body_markdown = _extract_string_field(candidate, "body_markdown")
    tags = _extract_list_field(candidate, "tags")
    related_paths = _extract_list_field(candidate, "related_paths") or _extract_list_field(candidate, "related_slugs")

    if not title:
        title = "Recovered Note"
    if not body_markdown:
        body_markdown = candidate[:8_000]

    return {
        "title": title,
        "slug": slug,
        "folder": folder,
        "tags": tags,
        "body_markdown": body_markdown,
        "related_paths": related_paths,
    }


def _iter_json_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(value: str) -> None:
        item = value.strip()
        if not item or item in seen:
            return
        seen.add(item)
        candidates.append(item)

    for fenced in JSON_FENCE_PATTERN.findall(text):
        _add(fenced)

    for balanced in _extract_balanced_json_values(text):
        _add(balanced)

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        _add(text[start : end + 1])

    arr_start = text.find("[")
    arr_end = text.rfind("]")
    if arr_start != -1 and arr_end != -1 and arr_end > arr_start:
        _add(text[arr_start : arr_end + 1])

    return candidates


def _extract_balanced_json_values(text: str) -> list[str]:
    stack: list[str] = []
    start_index: int | None = None
    in_string = False
    escaped = False
    values: list[str] = []

    for idx, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
                continue
            if char == "\\":
                escaped = True
                continue
            if char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
            continue

        if char in "{[":
            if not stack:
                start_index = idx
            stack.append(char)
            continue

        if char in "}]":
            if not stack:
                continue
            opener = stack[-1]
            if (opener == "{" and char != "}") or (opener == "[" and char != "]"):
                continue
            stack.pop()
            if not stack and start_index is not None:
                values.append(text[start_index : idx + 1])
                start_index = None

    return values


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = _strip_reasoning_blocks(text).strip().lstrip("\ufeff")
    for candidate in _iter_json_candidates(stripped):
        try:
            return _loads_json_object(candidate)
        except json.JSONDecodeError:
            continue

    fallback = _build_fallback_object(stripped)
    if fallback is not None:
        return fallback

    raise ValueError("Could not extract JSON object from model output.")

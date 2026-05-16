from __future__ import annotations

import os
from typing import Any

from ollama import Client


DEFAULT_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")


def chat_with_ollama(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    host: str = DEFAULT_OLLAMA_HOST,
    temperature: float = 0.1,
    options: dict[str, Any] | None = None,
) -> str:
    client = Client(host=host)
    merged: dict[str, Any] = dict(options or {})
    merged.setdefault("temperature", temperature)
    response: dict[str, Any] = client.chat(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        options=merged,
    )
    message = response.get("message", {})
    content = message.get("content")
    if not content:
        raise RuntimeError("Ollama returned an empty response.")
    return str(content)

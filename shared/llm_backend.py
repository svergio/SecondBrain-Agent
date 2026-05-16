from __future__ import annotations

import os
from typing import Any

from groq import Groq

from shared.ollama_chat import chat_with_ollama


def _get_env_float(name: str) -> float | None:
    raw = os.getenv(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _get_env_int(name: str) -> int | None:
    raw = os.getenv(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _chat_with_groq(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
) -> str:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not set.")

    request_kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": _get_env_float("GROQ_TEMPERATURE") or temperature,
        "stream": False,
    }

    max_tokens = _get_env_int("GROQ_MAX_COMPLETION_TOKENS")
    if max_tokens is not None:
        request_kwargs["max_completion_tokens"] = max_tokens

    reasoning_effort = os.getenv("GROQ_REASONING_EFFORT")
    if reasoning_effort:
        request_kwargs["reasoning_effort"] = reasoning_effort

    client = Groq(api_key=api_key)
    completion = client.chat.completions.create(**request_kwargs)
    content = completion.choices[0].message.content
    if not content:
        raise RuntimeError("Groq returned an empty response.")
    return str(content)


def chat_text(
    *,
    provider: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    ollama_host: str,
    ollama_options: dict[str, Any] | None = None,
) -> str:
    normalized = provider.strip().lower()
    if normalized == "groq":
        groq_model = os.getenv("GROQ_MODEL", model)
        if not groq_model:
            raise RuntimeError("GROQ_MODEL is not set.")
        return _chat_with_groq(
            model=groq_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
        )

    if normalized == "ollama":
        return chat_with_ollama(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            host=ollama_host,
            temperature=temperature,
            options=ollama_options,
        )

    raise ValueError(f"Unsupported LLM provider: {provider}")

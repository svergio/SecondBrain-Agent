"""Thin TypeSafe System One (Jev) client — our own, no third-party secondbrain CLI."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)


def jev_enabled() -> bool:
    return os.environ.get("JEV_ENABLED", "0").strip() in {"1", "true", "yes", "on"}


def _api_key() -> str:
    return (
        os.environ.get("TYPESAFE_API_KEY")
        or os.environ.get("AI_GATEWAY_API_KEY")
        or os.environ.get("JEV_API_KEY")
        or ""
    ).strip()


def _base_url() -> str:
    return (os.environ.get("JEV_BASE_URL") or "https://api.typesafe.ai/v1/systemone").strip().rstrip("/")


def _model() -> str:
    return (os.environ.get("JEV_MODEL") or "jev-latest").strip() or "jev-latest"


def system_one(state: str, questions: dict[str, Any], *, timeout: int = 60) -> dict[str, Any]:
    """POST /v1/systemone. Returns parsed JSON. Raises on hard HTTP errors when enabled."""
    if not jev_enabled():
        return {"disabled": True, "answers": {}, "model": _model()}
    key = _api_key()
    if not key:
        log.warning("JEV_ENABLED but no TYPESAFE_API_KEY/AI_GATEWAY_API_KEY — treating as disabled")
        return {"disabled": True, "answers": {}, "model": _model(), "warning": "missing_api_key"}

    payload = {"model": _model(), "state": state, "questions": questions}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _base_url(),
        data=data,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"Jev HTTP {exc.code}: {detail or exc.reason}") from exc


def choice(state: str, question_id: str, instructions: str, criteria: dict[str, str]) -> dict[str, Any]:
    resp = system_one(
        state,
        {question_id: {"type": "choice", "instructions": instructions, "criteria": criteria}},
    )
    if resp.get("disabled"):
        return {"disabled": True, "choice": None, "confidence": 0.0, "probabilities": {}}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {
        "choice": ans.get("choice"),
        "confidence": float(ans.get("confidence") or 0.0),
        "probabilities": ans.get("probabilities") or {},
        "raw": ans,
    }


def score(state: str, question_id: str, instructions: str, criteria: list[str]) -> dict[str, Any]:
    resp = system_one(
        state,
        {question_id: {"type": "score", "instructions": instructions, "criteria": criteria}},
    )
    if resp.get("disabled"):
        return {"disabled": True, "score": None, "confidence": 0.0, "probabilities": {}}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {
        "score": ans.get("score"),
        "confidence": float(ans.get("confidence") or 0.0),
        "probabilities": ans.get("probabilities") or {},
        "raw": ans,
    }


def noul(
    state: str,
    question_id: str,
    instructions: str,
    criteria: dict[str, str] | None = None,
) -> dict[str, Any]:
    q: dict[str, Any] = {"type": "noul", "instructions": instructions}
    if criteria:
        q["criteria"] = criteria
    resp = system_one(state, {question_id: q})
    if resp.get("disabled"):
        return {"disabled": True, "noul": None}
    ans = (resp.get("answers") or {}).get(question_id) or {}
    return {"noul": ans.get("noul"), "raw": ans}


def ask_many(state: str, questions: dict[str, Any]) -> dict[str, Any]:
    """Batch multiple questions in one System One call."""
    return system_one(state, questions)

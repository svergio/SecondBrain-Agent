from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from second_brain import config, llm


class _Upstream502(Exception):
    status_code = 502


class _FakeLLM:
    def __init__(self, errors: list[BaseException]) -> None:
        self.errors = list(errors)
        self.calls = 0

    def invoke(self, _msgs: Any) -> str:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


@pytest.fixture(autouse=True)
def _no_probe_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "invalidate_api_base_cache", lambda: None)
    monkeypatch.setattr(config, "probe_api_base", lambda *a, **k: True)


def test_502_is_retried_once() -> None:
    fake = _FakeLLM([_Upstream502("slot unloaded")])
    assert llm.invoke_with_upstream_retry(fake, [], phase="curate-write") == "ok"
    assert fake.calls == 2


def test_connection_error_is_retried_once() -> None:
    fake = _FakeLLM([httpx.ConnectError("zt blip")])
    assert llm.invoke_with_upstream_retry(fake, [], phase="curate-write") == "ok"
    assert fake.calls == 2


def test_read_timeout_is_not_retried() -> None:
    fake = _FakeLLM([httpx.ReadTimeout("slow prefill")])
    with pytest.raises(httpx.ReadTimeout):
        llm.invoke_with_upstream_retry(fake, [], phase="curate-write")
    assert fake.calls == 1


def test_second_502_is_raised() -> None:
    fake = _FakeLLM([_Upstream502("a"), _Upstream502("b")])
    with pytest.raises(_Upstream502):
        llm.invoke_with_upstream_retry(fake, [], phase="curate-write")
    assert fake.calls == 2


def test_agent_model_calls_retry_502() -> None:
    from second_brain.harness import UpstreamRetryMiddleware

    calls = {"n": 0}

    def handler(_request: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _Upstream502("slot unloaded")
        return "response"

    assert UpstreamRetryMiddleware(phase="curate-write").wrap_model_call(object(), handler) == "response"
    assert calls["n"] == 2


def test_sized_timeout_grows_past_watchdog_and_respects_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECOND_BRAIN_SLOT_WATCHDOG_SEC", "600")
    small = config.sized_call_timeout_sec(input_chars=5_000, max_tokens=2048)
    large = config.sized_call_timeout_sec(input_chars=76_000, max_tokens=16384)
    assert small < large
    assert large > 660
    soft = config.sized_call_timeout_sec(input_chars=76_000, max_tokens=16384, ceiling=1800)
    assert soft == min(large, 1800.0)
    assert config.sized_call_timeout_sec(input_chars=76_000, max_tokens=16384, ceiling=900) == 900.0


def test_decide_prompt_stays_under_25k_chars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.pipelines import curation as cur

    seen: dict[str, str] = {}

    def fake_oneshot(**kwargs: Any) -> str:
        seen.update(system=kwargs["system"], user=kwargs["user"], max_tokens=str(kwargs["max_tokens"]))
        return '{"delete": [], "groups": [], "singles": []}'

    monkeypatch.setattr(cur, "_oneshot_text", fake_oneshot)
    summaries = [
        {
            "rel": f"Raw/grok-very-long-chat-title-number-{i:02d}-2026-11-03.md",
            "chars": 40_000,
            "turns_count": 30,
            "title": f"Очень длинный заголовок чата номер {i} про homelab, GPU и DWH",
            "user_preview": "Пользователь спрашивает очень подробно " * 20,
            "assistant_preview": "Ассистент отвечает очень подробно " * 20,
            "is_smoke_hint": False,
            "decision_action_hint": "single",
            "decision_family_hint": "Homelab",
        }
        for i in range(35)
    ]
    catalog = [
        {"rel": f"Raw/related-{i}.md", "title": f"related {i} " * 5, "first_user_line": "вопрос " * 40}
        for i in range(40)
    ]
    cur.decide_curation_plan(tmp_path, summaries, decision_model="qwen4-35b-iq2", catalog=catalog, findings="KEEP x | y")
    assert len(seen["system"]) + len(seen["user"]) < 25_000
    assert int(seen["max_tokens"]) <= 4096

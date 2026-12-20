from __future__ import annotations

import json
from pathlib import Path

import pytest

from second_brain.pipelines.thought import delete_raw_source

RECOVERY = (
    "---\nsource: grok\n---\n# Восстановление диска\n\n"
    "Вот ключ восстановления с картинки:\n\nZk/9fQe3TnW1++/uLc8RbYp2HsXa7Vd4GmJo6KtE=\n"
)
PLAIN = "---\nsource: grok\n---\n# Чат про iMac\n\nОбсудили адаптер HDD и Target Display.\n"


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    (tmp_path / "Raw").mkdir()
    return tmp_path


def _review_rows(vault: Path) -> list[dict]:
    path = vault / "Raw" / "_machine" / "needs-review.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    "text",
    [
        RECOVERY,
        "token: ghp_" + "a1B2" * 9,
        "OPENAI_API_KEY=sk-proj-" + "x9Y8" * 6,
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
        "пароль: Hunter2-secret!",
    ],
)
def test_secret_hits_detects_credentials(text: str) -> None:
    from second_brain.safety import secret_hits

    assert secret_hits(text)


def test_secret_hits_ignores_plain_chat() -> None:
    from second_brain.safety import secret_hits

    assert secret_hits(PLAIN) == []
    assert secret_hits("Ссылка https://grok.com/c/32c41a07-c7a1-4b1e-9d3f-0a1b2c3d4e5f и путь Wiki/Concepts/Homelab") == []


def test_secret_hits_ignores_urls_with_plus_and_padding() -> None:
    from second_brain.safety import secret_hits

    text = (
        "[iFixit](https://www.ifixit.com/Answers/View/Zk9fQe3TnW1+Lc8RbYp2HsXa7Vd4GmJo6KtE=) "
        "https://example.org/MORE+THAN+JUST+SKIN(S)+IN+THE+GAME%3a+HOW"
    )
    assert secret_hits(text) == []
    assert secret_hits("key dump:\nZk9fQe3TnW1+Lc8RbYp2HsXa7Vd4GmJo6KtE=\n") == ["base64_key"]


def test_raw_with_secrets_is_kept_and_flagged(vault: Path) -> None:
    rel = "Raw/grok-disk-recovery.md"
    (vault / rel).write_text(RECOVERY, encoding="utf-8")

    assert delete_raw_source(vault, rel) is False
    assert (vault / rel).is_file()
    rows = _review_rows(vault)
    assert [r["rel"] for r in rows] == [rel]
    assert rows[0]["reason"] == "secrets"
    dumped = json.dumps(rows, ensure_ascii=False)
    assert "Zk/9fQe3TnW1" not in dumped
    assert set(rows[0]["hits"]) <= {
        "recovery_phrase",
        "credential_assignment",
        "private_key_block",
        "provider_token",
        "base64_key",
    }


def test_plain_raw_is_still_deleted(vault: Path) -> None:
    rel = "Raw/grok-imac.md"
    (vault / rel).write_text(PLAIN, encoding="utf-8")

    assert delete_raw_source(vault, rel) is True
    assert not (vault / rel).exists()
    assert _review_rows(vault) == []

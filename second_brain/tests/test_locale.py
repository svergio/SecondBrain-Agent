from __future__ import annotations

import os

import pytest

from second_brain import config
from second_brain import thought_schema, wiki_schema


@pytest.fixture(autouse=True)
def _clear_locale_cache():
    config._LOCALE_PACK_CACHE.clear()
    yield
    config._LOCALE_PACK_CACHE.clear()
    os.environ.pop("SECOND_BRAIN_NOTE_LANGUAGE", None)


def test_locale_packs_load():
    ru = config.locale_pack("ru")
    en = config.locale_pack("en")
    assert ru.get("note_language") == "ru"
    assert en.get("note_language") == "en"
    assert "Write vault note" in config.note_language_instruction("ru")
    assert "in English" in config.note_language_instruction("en")


def test_wiki_headings_ru_default():
    os.environ.pop("SECOND_BRAIN_NOTE_LANGUAGE", None)
    headings = wiki_schema.required_headings("technology")
    assert "## Что это" in headings
    assert "## Источники" in headings


def test_wiki_headings_en_via_env(monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_NOTE_LANGUAGE", "en")
    config._LOCALE_PACK_CACHE.clear()
    headings = wiki_schema.required_headings("technology")
    assert "## What it is" in headings
    assert "## Sources" in headings
    assert "## Что это" not in headings


def test_thought_headings_en(monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_NOTE_LANGUAGE", "en")
    config._LOCALE_PACK_CACHE.clear()
    h2, h3 = config.required_thought_headings()
    assert "## Task" in h2
    assert "## Conclusion" in h2
    assert "### Notes" in h3


def test_thought_headings_ru():
    h2, h3 = config.required_thought_headings("ru")
    assert h2 == thought_schema.REQUIRED_H2
    assert h3 == thought_schema.REQUIRED_H3


def test_load_prompt_injects_note_language_instruction():
    prompts_dir = config.PROMPTS_DIR
    raw_wiki = (prompts_dir / "wiki_write.md").read_text(encoding="utf-8")
    assert "{note_language_instruction}" in raw_wiki
    assert "{decision_model}" in raw_wiki

    for name in (
        "thought_write.md",
        "curate_decide.md",
        "intake.md",
        "query.md",
        "default.md",
        "inkling_deep_search.md",
    ):
        raw = (prompts_dir / name).read_text(encoding="utf-8")
        assert "{" in raw  # still templated
        assert "{note_language_instruction}" in raw or "{decision_model}" in raw or "{tools_model}" in raw

    text = config.load_prompt("wiki_write.md")
    assert "{note_language_instruction}" not in text
    assert "Write vault note" in text or "note" in text.lower()
    assert "delegate_to_inkling" in text


def test_verify_wiki_en_accepts_english_headings(monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_NOTE_LANGUAGE", "en")
    config._LOCALE_PACK_CACHE.clear()
    md = """# Redis

## What it is
Redis is an in-memory data store used as cache and broker.

## Why it appears in the second brain
Homelab notes mention Redis for queues and sessions.

## How to install / download
Install via brew or docker.

## How to use
Start redis-server and connect with redis-cli.

## Limits and common traps
Data is volatile unless AOF/RDB is enabled.

## Related notes
- [[Homelab/_HOME]]

## Sources
### Vault
- [[Homelab/_HOME]]
### Web
- no verified URL
"""
    problems = wiki_schema.verify_wiki_markdown("technology", "Redis", md)
    assert problems == []


def test_verify_wiki_ru_still_works():
    md = """# Redis

## Что это
Redis — in-memory store.

## Зачем встречается во втором мозге
Очереди и кэш в Homelab.

## Как скачать / поставить
brew install redis

## Как использовать
redis-cli ping

## Ограничения и частые ловушки
Нет persistence по умолчанию.

## Связанные заметки
- [[Homelab/_HOME]]

## Источники
### Vault
- [[Homelab/_HOME]]
### Web
- нет проверенного URL
"""
    problems = wiki_schema.verify_wiki_markdown("technology", "Redis", md, lang="ru")
    assert problems == []

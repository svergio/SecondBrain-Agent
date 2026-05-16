# Архитектура

## Идея

SecondBrain-Agent поддерживает **персистентную wiki** в Obsidian vault `{VAULT_ROOT}`: сырьё в `raw/`, заметки в `wiki/`, `Research/`, `MOCs/`, `Projects/`, RAG через Smart Connections (`.smart-env/multi`). Код живёт в `{REPO_ROOT}`.

Поток по задумке:

```mermaid
flowchart LR
  incoming[raw/incoming PDF DOCX] --> convert[convert_incoming]
  convert --> raw[raw markdown]
  disks[SCAN_ROOTS] --> system[System scan]
  system --> syswiki[wiki/System Research]
  system --> inventory[raw/system-scan]
  raw --> sb[SecondBrain ingest]
  syswiki --> sb
  inventory --> sb
  sb --> wiki[wiki MOCs Projects Research]
  wiki --> we[Wiki Engineer]
  we --> rag[Smart Connections sync]
  rag --> query[rag query]
  wiki --> jury[Jury]
  jury --> cleaner[Cleaner]
```

## Агенты

| Агент | Модуль | Вход | Выход |
|-------|--------|------|-------|
| SecondBrain | `agents/secondbrain/` | `raw/*.md`, `.txt`, `.json` | Заметки в vault; raw → `processed/` |
| System | `agents/system/` | `{SCAN_ROOTS}` | `wiki/System`, `Research`, инвентарь JSONL |
| Wiki Engineer | `agents/wiki_engineer/` | Существующие `.md` | Wikilinks, split, MOC, отчёты |
| RAG | `rag/` + Smart Connections | Семантический поиск по индексу Obsidian | `{VAULT_ROOT}/.smart-env/multi` |
| Jury | `agents/jury/` | Граф + **RAG** (пробы + каталог индекса) + **тело** (LLM) | Отчёт: `findings` + `actions` в JuryReports |
| Cleaner | `agents/cleaner/` | Отчёт Jury + **тело заметок** (LLM, `rules/AGENT_RULES_Cleaner.md`) | Перемещения/архив с audit-логом |

Правила поведения LLM: `rules/AGENT_RULES_*.md`.

## RAG и контекст LLM (все агенты)

Чтобы **не отправлять весь vault** в промпт, каждый LLM-агент подмешивает топ-N чанков через `shared/rag_context.py` → Smart Connections (`{VAULT_ROOT}/.smart-env/multi`).

| Агент | Зачем RAG в промпте |
|-------|---------------------|
| SecondBrain | Связанные заметки при ingest raw |
| System | Связь scan/проекта с уже накопленной wiki |
| Wiki Engineer | Похожие заметки при split |
| Jury | Кандидаты (пробы + каталог) + cross-check в батче |
| Cleaner | Контекст при подтверждении move/archive/delete |

Исходный файл/чанк по-прежнему **обрезается** (`max_chars_per_call`, `max_note_body_chars`); RAG дополняет, а не заменяет лимиты.

Перед первым прогоном: `python main.py --agent rag --mode index`.

## Jury: эвристика + RAG + LLM

1. **Граф** — orphan/stale/duplicate по wikilinks и mtime.
2. **RAG** (`agents/jury/rag_candidates.py`) — семантические пробы по Smart Connections + опционально **все заметки из индекса** (`rag_index_full_pass`).
3. **LLM** — читает body и `rag_hits`, пишет `findings` и `actions` по `rules/AGENT_RULES_Jury.md`.

Перед health-check в автономном цикле должен быть актуальный индекс Smart Connections (стадия `smart_connections_sync` в pipeline).

## Автономный pipeline

`orchestrator/pipeline.py` — один проход:

1. **system_scan** — обход дисков, заметки System/Research, сырой инвентарь.
2. **secondbrain_ingest** — обычный raw (кроме `incoming/`, `processed/`, `system-scan/`, `.jsonl`).
3. **secondbrain_research_ingest** — только `raw/research/` (крупные исследования, отдельная модель).
4. **wiki_engineer_refactor** — связи и структура vault.
5. **smart_connections_sync** — проверка/ожидание обновления Smart Connections.

Состояние: `logs/run-state.json`.

## SecondBrain: крупные файлы

Для источников длиннее `max_chars_per_call`:

- разбиение по заголовкам или окнам;
- LLM на каждый chunk;
- merge в 1–4 atomic-заметки;
- в prompt подмешиваются свежие System/Research заметки и `scan-summary.json`.

Research-файлы (путь `raw/research` или размер ≥ порога) идут на **research-модель** (по умолчанию `deepseek-r1:70b`) и в папку **Research**.

## System: режимы

В `agents/system/config.yaml`:

- `crawl_mode: project` — семплирование по «проектам» (legacy).
- `crawl_mode: exhaustive` — глубокий обход с шардами `inventory-*.jsonl`, checkpoint и summary.

## Долгий цикл

`scripts/orchestrator_loop.py` повторяет: incoming → pipeline → опционально health-check (Jury + Cleaner dry-run по умолчанию).

Heartbeat: `logs/orchestrator-loop-heartbeat.json`.

## Структура репозитория

```
SecondBrain-Agent/
  agents/          # secondbrain, system, wiki_engineer, jury, cleaner
  orchestrator/    # pipeline.py
  rag/             # indexer, retriever, chunker
  shared/          # llm_backend, paths, file_walk, incoming_convert
  rules/           # промпты для агентов
  scripts/         # loop, ingest_raw_file, reset, smoke
  docs/            # эта документация
  main.py          # CLI
```

Vault (`{VAULT_ROOT}`), `config/paths.local.yaml` и `{LOG_DIR}` — только локально (см. `.gitignore` и `SECOND_BRAIN_LOG_DIR`).

# SecondBrain-Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

Автономный агентный движок для [Obsidian](https://obsidian.md): многошаговый tool-using harness, оркестрация моделей по ролям, гибридный retrieval (`vault_rag`: FTS5 + dense-эмбеддинги, опционально FAISS IVF / e-means), онлайн-сжатие контекста (Headroom) и длинный синтез заметок при конечных бюджетах контекста и выхода.

Работает с любым **OpenAI-совместимым** endpoint — локальным (Ollama, LM Studio, vLLM, llama.cpp / llama-swap, oMLX) или облачным (OpenRouter, OpenAI, DeepSeek, Together). Ролям (`decision` / `tools` / `vision` / `stt`) можно назначить разные model id или одну модель на все роли.

## Архитектура (контур управления)

Курация моделируется как **фазовый контур управления**, а не как один chat-completion:

1. **План / triage** (`decision`) — осмотр состояния vault, выбор пайплайн-действия.
2. **Разведка / staging** (`tools`) — многошаговый поиск, чтение vault, при необходимости веб-верификация, структурированные досье.
3. **Синтез / запись** (`decision`) — evergreen-заметки, wiki, слияния.
4. **Смена фазы** — при разделяемой VRAM брокер сериализует резидентность моделей и на границах запускает сборку мусора общего контекста.

Между фазами сохраняется **общая рабочая память**: session-транскрипты, персистентная доска задач, снимки ревизий и уплотняемые трассы tool-вызовов.

### Механизмы harness

| Механизм | Смысл |
|---|---|
| Перемежающиеся рассуждение и действия | Отделяет latent reasoning от текста действия; пишет пошаговый audit-trail (thought / tools) |
| Мягкая остановка с сохранением схем | На лимите шагов / детекции цикла: `tool_choice=none`, **схемы tools не снимаются** — KV-префикс system+tools остаётся переиспользуемым |
| Детектор повторов | Серии одинаковых tool+args (или строгая альтернация) → ранняя мягкая остановка |
| Динамический бюджет генерации | После сжатия: `room ≈ ⌊ctx·0.99⌋ − input` → clamp `max_tokens`, чтобы не переполнить контекст |
| GC общего контекста | На rotate: очереди, уплотнение session JSONL, завершённые todos, обрезка revision snapshots |
| Продолжение при лимите выхода | Если `finish_reason=length` — ограниченное число авто-продолжений со склейкой текста |
| Внешний compute-канал | SQL-аналитика (`duckdb_*`) и точный Python (`jupyter_exec`) вместо непроверенной арифметики в прозе |
| Retrieval-ориентированная онтология | Динамические тематические папки; эпистемические теги (`evidence`, `conclusion`, `definition`, `architecture`, `runbook`, …) |

## Возможности

- Пайплайны: курация Raw → семейные заметки, wiki, thought, VLM-ingest, PDF/DOCX, hybrid-оркестратор, Telegram + STT
- Инструменты: hybrid RAG / grep, запись через Obsidian REST (`put` / `patch` / `append`), веб-поиск и scrape, vision, skills, делегирование роли, DuckDB, Jupyter, todos
- Headroom + in-turn GC (дубликаты tool-payload, устаревшие ошибки, старые raw think-блоки) без разрыва пары `tool_calls` ↔ `ToolMessage`
- Опциональный FAISS IVF для крупных vault (`vault.rag.vec_index: faiss_ivf`)
- Agent skills в `.agents/skills/` (Obsidian markdown/bases/canvas, Headroom, аналитика)

## Быстрый старт (≈5 минут)

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# URL провайдера, API-ключ, путь к Obsidian vault

cp config/second_brain.example.yaml config/second_brain.yaml
# model id по ролям, allowlist тулов, потолки steps/tokens, разделы vault

python scripts/second_brainctl.py status
python scripts/second_brainctl.py incoming-convert
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
# длинный прогон:
# python scripts/second_brainctl.py orchestrate-hybrid --apply --full --sleep-seconds 20 --max-cycles 80
```

### Куда что писать

| Файл | Содержимое |
|---|---|
| `.env` | Секреты, URL провайдера (`LLM_BASE_URL` / `OMLX_BASE_URL`), ключи, путь к vault |
| `config/second_brain.yaml` | Модели по ролям, списки тулов, `max_steps` / `max_tokens`, RAG, locale, harness |

### Внешние зависимости

1. **Обязательно для живой записи в Obsidian:** [Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) — ключ и порт в `.env`.
2. **Опционально:** [SearXNG](https://docs.searxng.org/) для `web_search`.
3. **Опционально:** DuckDB MCP и Jupyter MCP (есть локальные Python-fallback).
4. **Опционально:** Telegram-бот + STT (GigaAM / Whisper / совместимый ASR).
5. **Опционально:** `faiss-cpu` при `faiss_ivf`.

Подробнее: [docs/getting-started.md](docs/getting-started.md) · [docs/installation.md](docs/installation.md) · [docs/configuration.md](docs/configuration.md)

## Роли моделей

Идентификаторы задаёте вы в YAML/env; в коде фигурируют только роли:

| Роль | Функция |
|---|---|
| `decision` | Планирование, batch-triage, длинный синтез |
| `tools` | Многошаговый retrieval, staging-досье, mid-batch research-делегирование |
| `vision` | Скриншоты / слабый OCR |
| `stt` | Распознавание речи (`audio-ingest`, Telegram voice, `transcribe_audio`) |

При `provider.swap_manage_vram: true` брокер держит **одну резидентную фазу модели** (удобно для локальных swap-роутеров). Для облачных API — `false`.

Ориентиры потолков пайплайнов (переопределяются YAML):

| Pipeline | `max_steps` | `max_tokens` |
|---|---:|---:|
| `hybrid_planner` | 24 | 4096 |
| `curate_decide` | 16 | 8192 |
| `curate_stage` | 32 | 12288 |
| `curate_write` / `thought_write` | 3–4 | 16k–24k (+ continuation) |

## Документация

| Документ | Тема |
|---|---|
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск и CLI |
| [docs/installation.md](docs/installation.md) | Python, Obsidian REST, SearXNG |
| [docs/configuration.md](docs/configuration.md) | `.env` vs YAML, провайдеры, RAG, STT |
| [docs/architecture.md](docs/architecture.md) | Harness, брокер, пайплайны |
| [docs/paths.md](docs/paths.md) | Раскладка vault |
| [docs/obsidian.md](docs/obsidian.md) | Разделы, bases, защищённые папки |

## Структура репозитория

```
second_brain/                 # Python-пакет (harness, broker, pipelines, tools)
.agents/skills/               # Опциональные agent skills
config/second_brain.example.yaml
scripts/second_brainctl.py
requirements.txt
.env.example
docs/
```

## Тесты

```bash
pip install -r requirements.txt
PYTHONPATH=. pytest second_brain/tests -q -k 'not emeans_ivf_search_roundtrip'
```

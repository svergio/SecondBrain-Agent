# SecondBrain-Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

Автономный агентный движок для [Obsidian](https://obsidian.md): **OpenCode-style** ReAct-харнес, тандем ролей `decision` ↔ `tools` (MoE Brain + Hands), гибридный локальный RAG (`vault_rag`: FTS5 + эмбеддинги, опционально FAISS IVF / e-means), Headroom-сжатие контекста и длинные «giga-notes».

Работает с **любым OpenAI-совместимым API** — локальным (Ollama, LM Studio, vLLM, llama.cpp / llama-swap, oMLX) или облачным (OpenRouter, OpenAI, DeepSeek, Together). Обычно две модели по ролям (`decision` / `tools`) плюс `vision` / `stt`; можно одну модель на всё.

## Что изменилось (harness rework)

Харнес больше не «короткий ReAct с тугими потолками». Он ближе к OpenCode / Cursor agent loop:

| Механизм | Поведение |
|---|---|
| Interleaved thinking | `enable_thinking` + извлечение `reasoning_content` / `<think>`; трасса `[agent-step]` (thought + tools) |
| KV-safe soft landing | На лимите шагов / doom-loop: `tool_choice=none`, **схемы tools не снимаются** (кэш system+tools живёт) |
| Doom-loop detector | 3× одинаковый tool+args (или A-B-A-B) → мягкое приземление |
| Dynamic `outputLimit` | После Headroom: `room ≈ floor(ctx×0.99) − input` → `max_tokens` не взрывает контекст |
| Shared-context GC | На `rotate_to`: очереди, session JSONL, todos, revision snapshots, `gc.collect()` |
| Persistent todos | `todowrite` / `todoread` — общий план Qwen ↔ Inkling между ротациями |
| Giga-note continuation | При `finish_reason=length` — до 2 авто-продолжений со склейкой текста |
| Compute tools | `duckdb_query` / `duckdb_schema` / `jupyter_exec` (+ skills `duckdb-analytics`, `jupyter-python`) |
| Dynamic families | Новые тематические папки vault + epistemic tags (`evidence`, `conclusion`, `architecture`, …) |

Типичный overnight-цикл: **plan (`decision`) → curate-decide → rotate → stage (`tools` / Inkling Hands) → rotate → synthesize / write (`decision`)**.

## Возможности

- Пайплайны: курация Raw → evergreen-заметки, wiki, thought, VLM-ingest, PDF/DOCX, hybrid-оркестратор, Telegram + STT
- Инструменты: `vault_rag` / `vault_grep` / Obsidian MCP-REST (`obsidian_put`/`patch`/`append`) / web / scrape / vision / skills / `delegate_to_inkling` / DuckDB / Jupyter / todos
- Headroom + in-turn GC (дубликаты tool-output, stale errors, старые `<think>`) без разрыва `tool_calls` ↔ `ToolMessage`
- Model broker: одна GPU-фаза за раз, `gc_shared_context` на границах rotate
- Skills в `.agents/skills/` (Obsidian markdown/bases/canvas, Headroom, DuckDB, Jupyter)

## Быстрый старт (≈5 минут)

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# В .env: URL провайдера, API-ключ, путь к Obsidian vault

cp config/second_brain.example.yaml config/second_brain.yaml
# В YAML: id моделей по ролям, тулы и max_steps пайплайнов, тематические разделы vault

python scripts/second_brainctl.py status
python scripts/second_brainctl.py incoming-convert
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
# длинный прогон:
# python scripts/second_brainctl.py orchestrate-hybrid --apply --full --sleep-seconds 20 --max-cycles 80
```

### Что куда писать

| Файл | Содержимое |
|---|---|
| `.env` | Секреты, URL провайдера (`LLM_BASE_URL` / `OMLX_BASE_URL`), ключи, путь к vault |
| `config/second_brain.yaml` | Модели по ролям, списки тулов, `max_steps` / `max_tokens`, RAG, locale, harness |

### Внешние зависимости

1. **Обязательно для записи в Obsidian:** [Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) — ключ и порт в `.env`.
2. **Опционально:** [SearXNG](https://docs.searxng.org/) для `web_search`.
3. **Опционально:** DuckDB MCP (`:4041`) и Jupyter MCP (`:4040`) — иначе сработают локальные fallback.
4. **Опционально:** Telegram-бот + STT (GigaAM / Whisper / Qwen-ASR).
5. **Опционально:** `faiss-cpu` при `vault.rag.vec_index: faiss_ivf`.

Подробнее: [docs/getting-started.md](docs/getting-started.md) · [docs/installation.md](docs/installation.md) · [docs/configuration.md](docs/configuration.md)

## Роли моделей

Имена id — в `config/second_brain.yaml` (или env). В коде только роли:

| Роль | Назначение |
|---|---|
| `decision` | Планирование, triage/decide, синтез giga-notes / wiki (MoE Brain) |
| `tools` | DeepSearch / Vault Hands, stage-обогащение, mid-batch `delegate_to_inkling` |
| `vision` | Скриншоты, OCR слабого текста PDF |
| `stt` | Распознавание речи — default GigaAM `v4_rnnt` (`audio-ingest`, Telegram, `transcribe_audio`) |

При `provider.swap_manage_vram: true` брокер сериализует GPU-фазы (llama-swap / Ollama). Для облака — `false`.

Ориентиры потолков после rework (переопределяются YAML):

| Pipeline | `max_steps` | `max_tokens` |
|---|---:|---:|
| `hybrid_planner` | 24 | 4096 |
| `curate_decide` | 16 | 8192 |
| `curate_stage` / inkling delegate | 32 | 12288 |
| `curate_write` / thought | 3–4 | 16k–24k (+ continuation) |

## Документация

| Документ | Тема |
|---|---|
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск и CLI |
| [docs/installation.md](docs/installation.md) | Python, Obsidian REST, SearXNG |
| [docs/configuration.md](docs/configuration.md) | `.env` vs YAML, провайдеры, RAG, STT |
| [docs/architecture.md](docs/architecture.md) | Харнес, брокер, пайплайны |
| [docs/paths.md](docs/paths.md) | Структура vault |
| [docs/obsidian.md](docs/obsidian.md) | Тематические разделы, bases, защита папок |

## Структура репозитория

```
second_brain/                 # Python-пакет (harness, broker, pipelines, tools)
.agents/skills/               # Agent skills (Obsidian, DuckDB, Jupyter, Headroom)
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

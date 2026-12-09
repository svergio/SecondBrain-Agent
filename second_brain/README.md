# SecondBrain-Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

Автономный агентный движок для [Obsidian](https://obsidian.md): LangGraph ReAct-харнес, гибридный локальный RAG (`vault_rag`: FTS5 + эмбеддинги) и сжатие контекста через Headroom.

Работает с **любым OpenAI-совместимым API** — локальным (Ollama, LM Studio, vLLM, llama.cpp / llama-swap, oMLX) или облачным (OpenRouter, OpenAI, DeepSeek, Together). Можно назначить 2–3 модели по ролям (`decision` / `tools` / `vision`) или одну универсальную модель на все роли.

## Возможности

- ReAct-цикл тулов: ответы инструментов возвращаются в контекст как `ToolMessage`; после `max_steps` — мягкое приземление (`tools=[]` + финальный ответ)
- Пайплайны: курация Raw → заметки тематических разделов, wiki, thought-заметки, VLM-ingest, конвертация PDF/DOCX, hybrid-оркестратор
- Инструменты: `vault_rag` / grep / Obsidian Local REST / веб-поиск / scrape / vision / skills / делегирование на роль `tools`
- Headroom-сжатие длинных диалогов без потери связки `tool_calls` ↔ `ToolMessage`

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
```

### Что куда писать

| Файл | Содержимое |
|---|---|
| `.env` | Секреты, URL провайдера (`LLM_BASE_URL` / `OMLX_BASE_URL`), ключи, путь к vault |
| `config/second_brain.yaml` | Модели по ролям, списки тулов, `max_steps`, тематические разделы vault |

### Внешние зависимости

1. **Обязательно для живой записи в Obsidian:** плагин [Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) — ключ и порт в `.env`.
2. **Опционально:** [SearXNG](https://docs.searxng.org/) для `web_search` (или отключите веб-тулы в YAML).
3. **Опционально:** Telegram-бот для голосовых/аудио-пайплайнов.

Подробнее: [docs/getting-started.md](docs/getting-started.md) · [docs/installation.md](docs/installation.md) · [docs/configuration.md](docs/configuration.md)

## Роли моделей

Имена id задаёте вы в `config/second_brain.yaml` (или переопределяете через env). В коде и доках используются только роли:

| Роль | Назначение |
|---|---|
| `decision` | Синтез, курация, черновики wiki |
| `tools` | Агентные циклы с инструментами, hybrid-планировщик, mid-batch делегирование |
| `vision` | Скриншоты, OCR слабого текста PDF |
| `stt` | Распознавание речи — default GigaAM `v4_rnnt` (`audio-ingest`, Telegram voice, `transcribe_audio`) |

При `provider.swap_manage_vram: true` брокер сериализует GPU-фазы (удобно для llama-swap / Ollama). Для облачных API ставьте `false`.

## Документация

| Документ | Тема |
|---|---|
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск и CLI |
| [docs/installation.md](docs/installation.md) | Python, Obsidian REST, SearXNG |
| [docs/configuration.md](docs/configuration.md) | `.env` vs YAML, профили провайдеров |
| [docs/architecture.md](docs/architecture.md) | Харнес, брокер, пайплайны |
| [docs/paths.md](docs/paths.md) | Структура vault |
| [docs/obsidian.md](docs/obsidian.md) | Тематические разделы, bases, защита папок |

## Структура репозитория

```
second_brain/                 # Python-пакет
config/second_brain.example.yaml
scripts/second_brainctl.py
requirements.txt
.env.example
docs/
```

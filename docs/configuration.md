# Конфигурация

## Пути (главное)

| Источник | Файл / переменная |
|----------|-------------------|
| Локальный файл | `config/paths.local.yaml` ← из `config/paths.example.yaml` |
| Env | `SECOND_BRAIN_VAULT_ROOT`, `SECOND_BRAIN_SCAN_ROOTS` |
| Код | `shared/workspace.py` → `build_vault_paths()` |

Документация использует `{REPO_ROOT}`, `{VAULT_ROOT}`, `{SCAN_ROOTS}` — не конкретные диски.

Приоритет путей: yaml-override агента → `.env` → `paths.local.yaml` → fallback рядом с репо.

## Файлы агентов

| Файл | Содержание |
|------|------------|
| `agents/secondbrain/config.yaml` | Модели, лимиты ingest, RAG context |
| `agents/system/config.yaml` | Crawl, лимиты scan (без путей по умолчанию) |
| `agents/wiki_engineer/config.yaml` | Split, links |
| `agents/jury/config.yaml` | LLM, RAG probes, пороги |
| `agents/cleaner/config.yaml` | LLM, батчи |
| `rag/config.yaml` | Smart Connections RAG (директория `.smart-env`, ожидание reindex) |
| `rules/AGENT_RULES_*.md` | Промпты (в `{REPO_ROOT}/rules`) |

Пути vault в yaml **не обязательны** — наследуются из `paths.local.yaml` / env.

## RAG-контекст (все LLM-агенты)

| Переменная / yaml | Назначение |
|-------------------|------------|
| `RAG_CONTEXT_ENABLED` | Подмешивание чанков в промпт |
| `RAG_CONTEXT_TOP_K` | Чанков на запрос |
| `RAG_CONTEXT_MAX_TOTAL_CHARS` | Лимит символов блока |
| `rag_context_*` | То же в yaml агента |

Индекс: `{VAULT_ROOT}/.smart-env/multi`. Проверка/синхронизация: `python main.py --agent rag --mode index --reindex`.

## LLM

- `LLM_PROVIDER=ollama` | `groq`
- `OLLAMA_HOST`, `GROQ_*` — см. `.env.example`

## Jury / Cleaner

См. `agents/jury/config.yaml`, `agents/cleaner/config.yaml`, переменные `JURY_OLLAMA_MODEL`, `CLEANER_OLLAMA_MODEL`.

## SecondBrain

`SECOND_BRAIN_OLLAMA_MODEL`, `SECOND_BRAIN_MAX_CHARS_PER_CALL`, research-* — см. `.env.example`.

## Orchestrator loop

`ORCHESTRATOR_LOOP_HOURS`, `ORCHESTRATOR_LOOP_INTERVAL_MIN`, … — `.env.example`.

# SecondBrain-Agent

[English](README.md) | Русский

[![CI](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml/badge.svg?branch=test)](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Local-first харнес-агент для личного vault:** ReAct-цикл на LangGraph, стек middleware (бюджет / компакция / детект зацикливания), мульти-модельный broker, skills, сессии и работа с vault. Obsidian — слой данных, продукт — харнес.

Работает с любым OpenAI-совместимым API (локальным или облачным). Роли `decision` / `tools` / `vision` / `stt` — разные model id или одна модель на всё.

## Харнес за 30 секунд

```mermaid
flowchart LR
  loop[run_agent_loop] --> mw[Middleware stack]
  mw --> tb[ToolBudget<br/>soft landing]
  mw --> hr[Headroom<br/>dynamic outputLimit]
  mw --> dl[Repetition / doom-loop]
  mw --> tools[Tools + Skills]
  tools --> broker[ModelBroker<br/>decision / tools / vision]
  broker --> vault[Vault I/O<br/>files / optional REST]
  vault --> sess[Sessions JSONL<br/>todos · revisions]
  sess --> loop
```

Подробнее: [docs/cli.md](docs/cli.md) · [docs/harness.md](docs/harness.md) · [docs/architecture.md](docs/architecture.md)

## Ключевые решения

- **Soft landing** — при исчерпании бюджета шагов: `tool_choice=none`, схемы tools **не снимаются** (KV-префикс system+tools переиспользуется). Агента с заданным результатом (заметка с обязательными секциями, формат ответа) просят выдать сам результат, а не отчёт о работе. → [harness.md](docs/harness.md#soft-landing)
- **Гейт записи** — у заметки должны быть все обязательные секции с настоящим текстом и не должно быть статус-отчёта агента; только тогда удаляются её источники в Raw, каждый со снимком в `revisions`. Raw с ключами и паролями не удаляется и попадает в `needs-review.jsonl`. → [curation.md](docs/curation.md)
- **Динамический бюджет слотов** — `chat_slots` по умолчанию 3, как llama-server `-np 3`. Параллельные вызовы на `decision` (Qwen) и на `tools` (Inkling) ещё делят `chat_slot_max_chars` (80k) и пул `--kv-unified` (85% от `headroom_model_limit`). Короткие шарды идут до этого потолка. Промпт на 60-100k символов идёт соло. Запрос, который ждёт бюджет, всё ещё может светиться на прокси как in-flight. → [model-broker.md](docs/model-broker.md#чат-слоты-и-динамический-бюджет)
- **Сбои провайдера** — один повтор на 5xx и ошибку соединения в агентном цикле и oneshot-вызовах. Таймауты считаются по измеренным скоростям около 30 tok/s на prefill и 25 tok/s на decode. Slot watchdog снимает только зависший слот и не режет клиентский таймаут. Pipeline `timeout_sec` остаётся необязательным потолком. → [curation.md](docs/curation.md#сбои-провайдера)
- **Doom-loop detection** — канонизированные `(tool, args)`; 3× подряд или A-B-A-B → ранняя остановка; пути страниц нормализуются, поэтому `Wiki/X.md`, `/Wiki/X` и `[[Wiki/X|X]]` считаются одним вызовом. → [harness.md](docs/harness.md#doom-loop)
- **Hybrid RAG** — FTS5 + dense embeddings; default brute-force cosine, опционально spherical IVF (e-means) с fallback. → [architecture.md](docs/architecture.md) · `vault_rag*.py`
- **Калькулятор токенов** — `max_tokens` на выходе считается по конфигу (`token_budget:` в YAML: options, weights, tiers, cap) и доступен модели тулом `token_budget_calc`.
- **Тул `python_calc`** — точная математика в изолированном venv только со стандартной библиотекой, создаётся при первом вызове.
- **Provenance-проверка** — `wiki-audit` до LLM-судьи считает долю заявок с источником на странице (`wiki.provenance_min_ratio`); страницы без источников уходят на переписывание.
- **Eval навигации** — `second_brainctl.py eval-nav` сравнивает чистый RAG, навигацию по вики (`_HOME.md` + ссылки) и их объединение на наборе вопросов, офлайн и без LLM-судьи.

## Quickstart

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

Заполните `.env` и id в `models:` по [docs/user-setup.md](docs/user-setup.md). Затем:

![sb demo](docs/assets/sb-demo.gif)

```bash
scripts/sb ask "Что у меня в заметках про homelab?"
python scripts/second_brainctl.py status
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
```

| Файл | Содержимое |
|---|---|
| `.env` | Секреты, URL провайдера, vault path |
| `config/second_brain.yaml` | Роли моделей, tool allowlists, потолки, RAG, бюджет токенов |

**Зависимости:** заметки vault читаются и пишутся как файлы. [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) опционален (`vault.obsidian.rest: true`); SearXNG и STT — опционально.

## Пайплайны

| Команда | Что делает | Бюджет (ориентир) | Роль |
|---|---|---|---|
| `curate-raw` | Raw triage → delete / merge / single note | research читает карточки Raw, 4 шага, ход с тулами 640 токенов, шардов не больше `chat_slots` (потолок 3600 с) · decide 4k · write 6 шагов, `max_tokens` из калькулятора | decisions → tools → decision |
| `curate-repair` | вернуть источники заметок-скелетов в Raw, пометить заметки черновиками, откатить перезаписи Wiki | по умолчанию dry-run, `--apply` | — |
| `wiki-*` | extract / write / link / audit | extract ~8 · write из калькулятора (от 12k) | decision (+ tools research) |
| `thought-*` | deep evergreen notes | калькулятор + continuation | decision |
| `orchestrate-hybrid` | фазовый планнер поверх пайплайнов | planner 24×4k | decision plan, tools execute |
| `vlm-ingest` | скрины → Raw markdown | vision | vision |
| `incoming-convert` | PDF/DOCX → md | — | — |
| `audio-ingest` | STT → inbox | stt | stt |

Потолки переопределяются в YAML. Роли: `decision` (план/синтез), `tools` (многошаговый retrieval), `vision`, `stt`.

## Калькулятор токенов

```yaml
token_budget:
  max_output_cap: 65536
  options: [4096, 6144, 8192, 12288, 16384, 24576, 32768, 49152, 65536]
  tiers:
    - {tokens: 16384}
    - {tokens: 24576, min_score: 8000, min_sources: 2, min_code_blocks: 2}
    - {tokens: 32768, min_score: 16000, min_sources: 4, min_code_lines: 120}
```

Score считается из источников, символов, кода, URL и RAG-хитов с весами из `weights:`. Побеждает самый высокий подходящий tier, затем значение подгоняется под `options` и `max_output_cap` (env `SECOND_BRAIN_MAX_OUTPUT_TOKENS`). Чтобы агент писал длиннее, добавьте больше options и tiers.

## Документация

| Документ | Тема |
|---|---|
| [docs/harness.md](docs/harness.md) | Middleware, soft landing, стриминг, повторы, сессии |
| [docs/curation.md](docs/curation.md) | Гейт записи `curate-raw`, удаление Raw, секреты, бюджет research, `curate-repair`, аудит прогона |
| [docs/architecture.md](docs/architecture.md) | Слои, broker, пайплайны, RAG |
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск |
| [docs/installation.md](docs/installation.md) | Установка |
| [docs/user-setup.md](docs/user-setup.md) | Как перенести проект на свой vault, сервер и id моделей |
| [docs/configuration.md](docs/configuration.md) | `.env` / YAML |
| [AGENTS.md](AGENTS.md) | Заметки для агентов, которые меняют этот репозиторий |
| [docs/vault-rag.md](docs/vault-rag.md) | Гибридный поиск: FTS5 + эмбеддинги, RRF, IVF, rerank |
| [docs/model-broker.md](docs/model-broker.md) | Фазы, ротация моделей, остановка, chat slots, калькулятор токенов |
| [docs/skills.md](docs/skills.md) | Встроенные skills, allowlist, `list_skills` / `load_skill` |
| [docs/wiki-navigation.md](docs/wiki-navigation.md) | `_HOME.md`, `wiki_toc`, `vault_links`, инкрементальное обновление |
| [docs/paths.md](docs/paths.md) | Структура vault |
| [docs/obsidian.md](docs/obsidian.md) | Разделы, bases, защита |
| [CHANGELOG.md](CHANGELOG.md) | Изменения по версиям |
| [SECURITY.md](SECURITY.md) | Security |
| [LICENSE](LICENSE) | MIT |

## Roadmap

| Тема | Статус |
|---|---|
| CI pytest на ветке `test` | done |
| Перевод `docs/` на английский | planned |

```
second_brain/          # harness, broker, pipelines, tools
.agents/skills/        # agent skills
config/                # example YAML
scripts/second_brainctl.py
docs/
```

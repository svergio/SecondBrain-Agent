# SecondBrain-Agent: локальный ИИ-агент и CLI для вашего Obsidian-хранилища

[English](README.md) | Русский

[![CI](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/svergio/SecondBrain-Agent/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/svergio/SecondBrain-Agent)](https://github.com/svergio/SecondBrain-Agent/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

SecondBrain-Agent это локальный ИИ-агент и CLI для поиска ответов, курации черновиков и обслуживания личной базы знаний в Obsidian. Инструмент рассчитан на инженеров и исследователей, которые хранят второй мозг в обычных Markdown-файлах на диске: под капотом работают ReAct-цикл на LangGraph, middleware контроля бюджета и зацикливания, гибридный RAG и безопасная запись со снимками ревизий. Подходит любой OpenAI-совместимый API (Ollama, LM Studio, vLLM, llama-swap, OpenRouter): роли `decision`, `tools`, `handbook`, `maintainer`, `vision` и `stt` можно развести по разным моделям или назначить на одну локальную LLM.

![Демо sb CLI: вопросы к vault, чтение заметок, агенты, починка с подтверждением](docs/assets/sb-demo-ru.gif)

## Возможности

- **Агент-справочник (`sb ask`):** отвечает на вопросы по базе знаний без права записи, указывает пути к заметкам, поддерживает продолжение сессии (`--continue`) и опциональный веб-поиск (`--web`).
- **Агент-мейнтейнер (`sb maintain`):** проверяет статус хранилища, снимки ревизий и отчёты, собирает план починки и меняет файлы только после подтверждения в терминале (`--yes` для скриптов).
- **Быстрый осмотр без LLM (`sb read`, `sb plan`, `sb agents --watch`):** выводит заметки прямо в терминал, показывает чеклист гибридного планировщика и в реальном времени отслеживает активные `.pid`-локи, очередь брокера моделей и расход токенов.
- **Единый CLI (`sb <команда>`):** запускает любую операторскую команду `second_brainctl` с теми же флагами, а при вызове `sb` без аргументов открывает интерактивный чат со слэш-командами.
- **Гибридный RAG по Obsidian:** сочетает полнотекстовый поиск SQLite FTS5 с плотными эмбеддингами (`sentence-transformers` или внешний `/v1` endpoint), слиянием RRF, опциональным сферическим FAISS IVF (`e-means`) и реранком через Decisions.
- **Безопасная курация и гейт записи:** `curate-raw` удаляет исходники из `Raw/` только после проверки всех обязательных секций заметки и сохранения копии в `Raw/_machine/revisions/`, а файлы с ключами и паролями откладывает в `needs-review.jsonl`.
- **Local-first работа с файлами:** читает и пишет `.md` напрямую в папке хранилища; запущенный Obsidian и плагин Local REST API не обязательны.

## Быстрый старт

**Требования:** Python 3.11+ и любой OpenAI-совместимый LLM-сервер (локальный или облачный). Плагин [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api), SearXNG и распознавание речи (STT) подключаются по желанию.

```bash
git clone https://github.com/svergio/SecondBrain-Agent.git
cd SecondBrain-Agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .

cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

Укажите путь к хранилищу, адрес сервера и ID моделей в секции `models:` по инструкции [docs/user-setup.md](docs/user-setup.md). Без `pip install -e .` запускайте CLI как `./scripts/sb`.

```bash
# Задать вопрос по базе знаний (Handbook, только чтение)
sb ask "Что у меня в заметках про homelab?"

# Собрать план починки и применить после подтверждения (Maintainer)
sb maintain "Откати сломанные заметки за последний час"

# Прочитать заметку без LLM, посмотреть план или открыть живой монитор агентов
sb read Ideas/homelab.md
sb plan
sb agents --watch

# Интерактивный чат в терминале (/ask, /maintain, /read, /plan, /agents, /rag, /status)
sb

# Операторские пайплайны (любая команда second_brainctl доступна как sb <команда>)
sb status
sb curate-raw --max-files 10 --max-items 3
sb orchestrate-hybrid --once
```

| Файл | Содержимое |
|---|---|
| `.env` | Ключи API, URL провайдера (`LLM_BASE_URL`), абсолютный путь к vault (`SECOND_BRAIN_VAULT`), опционально `OBSIDIAN_REST=0` |
| `config/second_brain.yaml` | ID моделей по ролям, списки разрешённых тулов, лимиты шагов, настройки RAG и калькулятора токенов |

## Обзор команд CLI

Утилита `sb` объединяет агентский и операторский режимы без скрытого автопереключения между ними. Полный справочник: [docs/cli.md](docs/cli.md).

| Режим | Команда | Назначение |
|---|---|---|
| Агент | `sb` | Интерактивный чат в терминале (по умолчанию Handbook; команды `/ask`, `/maintain`, `/read`, `/plan`, `/agents`, `/rag`, `/status`, `/model`, `/new`, `/help`, `/quit`) |
| Агент | `sb ask "<вопрос>"` | Ответы по хранилищу с путями к заметкам, только чтение (`--continue SESSION`, `--web`, `--model`, `--print`) |
| Агент | `sb maintain "<задача>"` | Диагностика ревизий и отчётов, план ремонта и запись только после подтверждения (`--yes` в неинтерактивном режиме) |
| Агент | `sb read <путь>` | Вывод заметки в терминал без вызова LLM (`--full` снимает порог в ~400 строк) |
| Агент | `sb plan [--watch]` | Текущий чеклист `orchestrate-hybrid` из `Raw/_machine/hybrid-checklist.json` |
| Агент | `sb agents [--watch]` | Активные и устаревшие `.pid`-локи, очередь брокера моделей и свежие вызовы из `llm-usage.jsonl` |
| Оператор | `sb status` | Проверка доступности vault, локов, очередей и `/v1/models` у провайдера |
| Оператор | `sb curate-raw` | Разбор `Raw/`, параллельный research по карточкам, план decide и запись заметок через гейт |
| Оператор | `sb curate-repair` | Возврат исходников пустых заметок-скелетов в `Raw/`, пометка черновиков, откат перезаписей Wiki (`--apply`) |
| Оператор | `sb orchestrate-hybrid` | Фазовый ReAct-планировщик поверх пайплайнов курации, вики и обслуживания (`--once`) |
| Оператор | `sb vault-rag-search` / `sb vault-rag-reindex` | Поиск по гибридному индексу SQLite FTS5 + эмбеддинги и его пересборка |
| Оператор | `sb maintain-revisions` / `sb maintain-rollback` / `sb maintain-quarantine` | Просмотр снимков ревизий, откат правок и отправка проблемных файлов в карантин |

## Как устроен харнес: архитектура на LangGraph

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

Подробности архитектуры и рантайма: [docs/cli.md](docs/cli.md) · [docs/harness.md](docs/harness.md) · [docs/architecture.md](docs/architecture.md)

### Ключевые решения

- **Soft landing:** при исчерпании бюджета шагов выставляется `tool_choice=none` без удаления схем тулов (сохраняется KV-префикс `system+tools`), а от агента с заданным результатом требуется готовая заметка или ответ по формату, а не отчёт о проделанной работе. См. [harness.md](docs/harness.md#soft-landing).
- **Гейт записи:** синтезированная заметка должна содержать все обязательные секции с осмысленным текстом и без фраз статус-отчёта; только после этого её исходники в `Raw/` удаляются со снимком в `revisions`, а файлы с ключами и паролями остаются на месте и пишутся в `needs-review.jsonl`. См. [curation.md](docs/curation.md).
- **Динамический бюджет слотов:** `chat_slots` по умолчанию равен 3 (под `llama-server -np 3`), при этом параллельные вызовы `decision` и `tools` делят лимит `chat_slot_max_chars` (80k) и общий KV-пул (85% от `headroom_model_limit`), поэтому лёгкие шарды идут параллельно, а промпты на 60-100k символов выполняются соло. См. [model-broker.md](docs/model-broker.md#чат-слоты-и-динамический-бюджет).
- **Сбои провайдера:** цикл агента и одиночные вызовы делают один повтор при ошибках 5xx и обрывах соединения, считают таймауты из измеренной скорости prefill (~30 tok/s) и decode (~25 tok/s), а slot watchdog выгружает только зависший слот без урезания клиентского таймаута. См. [curation.md](docs/curation.md#сбои-провайдера).
- **Защита от зацикливания (doom-loop):** вызовы тулов канонизируются по `(tool, args)` с нормализацией путей (`Wiki/X.md`, `/Wiki/X` и `[[Wiki/X|X]]` считаются одной целью), и цикл прерывается при 3 повторах подряд или паттерне A-B-A-B. См. [harness.md](docs/harness.md#doom-loop).
- **Гибридный RAG:** объединяет SQLite FTS5 и плотные эмбеддинги; по умолчанию используется точный косинусный поиск (brute-force), опционально включается сферический IVF (`e-means`) с автоматическим fallback. См. [architecture.md](docs/architecture.md) и [vault-rag.md](docs/vault-rag.md) (`vault_rag*.py`).
- **Калькулятор бюджета токенов:** выходной `max_tokens` вычисляется по секции `token_budget:` в YAML (options, weights, tiers, cap) и доступен самой модели через тул `token_budget_calc`.
- **Тул `python_calc`:** выполняет точные вычисления в изолированном Python venv только со стандартной библиотекой, который создаётся при первом обращении.
- **Проверка источников (provenance check):** `wiki-audit` до вызова LLM-судьи считает долю утверждений со ссылками на источники (`wiki.provenance_min_ratio`) и возвращает слабо подтверждённые страницы на переписывание.
- **Оценка навигации (`eval-nav`):** команда `second_brainctl.py eval-nav` офлайн и без LLM-судьи сравнивает чистый RAG, обход вики через `_HOME.md` и ссылки, а также их объединение на контрольном наборе вопросов.

## Пайплайны

| Команда | Что делает | Бюджет (ориентир) | Роль |
|---|---|---|---|
| `curate-raw` | Разбор `Raw/`: удаление шума, слияние или запись карточки | Research: 4 шага, ход с тулами 640 токенов, шардов до `chat_slots` (потолок 3600 с); decide: 4k токенов; write: 6 шагов, `max_tokens` из калькулятора | `decisions` -> `tools` -> `decision` |
| `curate-repair` | Возврат исходников заметок-скелетов в `Raw/`, перевод в черновики, откат перезаписей Wiki | По умолчанию dry-run; запись с флагом `--apply` | нет |
| `wiki-*` | Извлечение тем, написание страниц, перелинковка и аудит ссылок | Extract: ~8 шагов; write: из калькулятора (от 12k) | `decision` (+ `tools` на research) |
| `thought-*` | Глубокие evergreen-заметки по материалам из `Raw/` | Бюджет из калькулятора + continuation | `decision` |
| `orchestrate-hybrid` | Фазовый ReAct-планировщик поверх пайплайнов | Planner: до 24 шагов по 4k токенов | `decision` планирует, `tools` выполняет |
| `vlm-ingest` | Перевод скриншотов и изображений в Markdown внутри `Raw/` | Одиночный вызов мультимодальной модели | `vision` |
| `incoming-convert` | Конвертация PDF и DOCX из `Raw/incoming/` в Markdown | Детерминированный парсер (+ VLM fallback при необходимости) | нет / `vision` |
| `audio-ingest` | Расшифровка аудиофайлов из `Raw/incoming/` в `Raw/inbox/` | Одиночный вызов ASR | `stt` |

Все лимиты переопределяются в `config/second_brain.yaml`. Роли моделей: `decision` (планирование и синтез), `tools` (многошаговый поиск и сбор контекста), `handbook` (ответы по базе), `maintainer` (план ремонта), `vision`, `stt`, `decisions`.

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

Оценка (`score`) складывается из числа источников, объёма текста в символах, блоков кода, URL и хитов RAG с весами из `weights:`. Выбирается самый высокий подходящий уровень (`tiers`), после чего значение округляется вниз до ближайшего из `options` и ограничивается `max_output_cap` (переменная окружения `SECOND_BRAIN_MAX_OUTPUT_TOKENS`). Чтобы разрешить агенту писать более длинные заметки, добавьте ступени в `options` и `tiers`.

## Документация

| Документ | Тема |
|---|---|
| [docs/README.md](docs/README.md) | Оглавление документации |
| [docs/cli.md](docs/cli.md) | Единый CLI `sb`: Handbook, Maintainer, интерактивный чат, команды оператора |
| [docs/getting-started.md](docs/getting-started.md) | Первый запуск и основные сценарии работы |
| [docs/installation.md](docs/installation.md) | Зависимости Python, опциональная настройка Obsidian REST и SearXNG |
| [docs/user-setup.md](docs/user-setup.md) | Перенос проекта на свой vault, LLM-сервер и собственные ID моделей |
| [docs/configuration.md](docs/configuration.md) | Переменные `.env`, ключи `config/second_brain.yaml`, профили провайдеров |
| [docs/architecture.md](docs/architecture.md) | Слои системы, ReAct-цикл, ModelBroker, Headroom, пайплайны |
| [docs/harness.md](docs/harness.md) | Стек middleware, soft landing, защита от зацикливания, повторы, сессии |
| [docs/curation.md](docs/curation.md) | Гейт записи `curate-raw`, удаление Raw, защита секретов, бюджет research, `curate-repair`, аудит |
| [docs/vault-rag.md](docs/vault-rag.md) | Гибридный поиск: SQLite FTS5 + эмбеддинги, RRF, FAISS IVF, реранк Decisions |
| [docs/model-broker.md](docs/model-broker.md) | Очередь фаз, ротация моделей в VRAM, корректная остановка, chat slots, бюджет токенов |
| [docs/skills.md](docs/skills.md) | Встроенные навыки агентов, allowlist, тулы `list_skills` и `load_skill` |
| [docs/wiki-navigation.md](docs/wiki-navigation.md) | Навигация через `_HOME.md`, `wiki_toc`, `vault_links`, инкрементальное обновление |
| [docs/paths.md](docs/paths.md) | Структура папок хранилища и служебные каталоги `_machine` |
| [docs/obsidian.md](docs/obsidian.md) | Тематические разделы (`families`), bases, canvases, защищённые папки |
| [AGENTS.md](AGENTS.md) | Правила для ИИ-агентов, работающих с кодом репозитория |
| [CHANGELOG.md](CHANGELOG.md) | История релизов и инструкции по обновлению |
| [SECURITY.md](SECURITY.md) | Политика безопасности и работа с секретами |
| [LICENSE](LICENSE) | Лицензия MIT |

## Roadmap

| Задача | Статус |
|---|---|
| Единый CLI `sb` с агентами `ask` (Handbook) и `maintain` (Maintainer) | готово (v2.0.0) |
| Прогон pytest в CI на ветках `main` и `test` | готово |
| Перевод документации в `docs/` на английский язык | запланировано |

```
second_brain/          # харнес, брокер моделей, пайплайны, CLI, тулы
.agents/skills/        # встроенные навыки агентов
config/                # шаблон конфигурации YAML
scripts/               # точки входа sb и second_brainctl.py
docs/                  # техническая документация и справочник CLI
```

## Частые вопросы (FAQ)

### Обязательно ли держать Obsidian открытым?
Нет. Хранилище представляет собой обычную папку с `.md`-файлами. Если выставить `vault.obsidian.rest: false` в `config/second_brain.yaml` (или `OBSIDIAN_REST=0` в `.env`), агенты читают и пишут файлы напрямую на диске. Плагин [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) нужен только тогда, когда вы хотите проводить операции через запущенное приложение Obsidian.

### Какие локальные и облачные серверы моделей поддерживаются?
Подойдёт любой сервер с OpenAI-совместимым `/v1` API: Ollama, LM Studio, `llama-server`, llama-swap, vLLM, а также облачные провайдеры вроде OpenRouter и OpenAI. Базовый адрес задаётся в `LLM_BASE_URL` внутри `.env`, а конкретные имена моделей прописываются в секции `models:` файла `config/second_brain.yaml`.

### Можно ли запустить всё на одной модели?
Да. Укажите один и тот же ID модели для `decision`, `tools`, `handbook` и `maintainer` в `config/second_brain.yaml`. Если сервер не поддерживает классификатор `/v1/systemone`, отключите его через `decisions.enabled: false`. Модели `vision` и `stt` вызываются только в пайплайнах `vlm-ingest` и `audio-ingest`.

### Насколько безопасно доверять агенту запись в хранилище?
Хранилище защищено на трёх уровнях:
1. **Гейт записи:** `curate-raw` проверяет наличие всех обязательных секций с содержательным текстом и отсутствие шаблонных отчётов агента. Черновики никогда не приводят к удалению исходников из `Raw/`.
2. **Снимки ревизий и фильтр секретов:** перед удалением любого файла из `Raw/` его полная копия сохраняется в `Raw/_machine/revisions/`. Исходники, в которых обнаружены API-ключи, пароли, приватные ключи или seed-фразы, не удаляются и заносятся в `Raw/_machine/needs-review.jsonl`.
3. **Подтверждение перед ремонтом:** агент `sb maintain` на этапе анализа использует только инструменты чтения, показывает готовый план и запрашивает подтверждение `Apply these N changes? [y/N]` перед записью.

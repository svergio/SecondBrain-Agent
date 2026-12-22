# CLI `sb` (SecondBrain-Agent 2.0)

Единая точка входа: **два режима** без авто-переключения между ними.

1. **Агентские команды** — для повседневной работы с хранилищем (`ask`, `maintain`, интерактивный чат).
2. **Команды оператора** — тот же набор, что у `scripts/second_brainctl.py`, с теми же флагами (`sb maintain-revisions`, `sb orchestrate-hybrid`, …).

## Установка

```bash
pip install -e .
# или без установки:
chmod +x scripts/sb
export PYTHONPATH=.
```

Зависимости терминала: `rich`, `prompt_toolkit` (уже в `requirements.txt`).

## Агентские команды

### Справка и версия

```bash
sb help
sb version
```

### Handbook — вопросы по vault (только чтение)

```bash
sb ask "Где описан homelab?"
sb --print "краткий ответ для скрипта"   # то же, что ask, без цветов
sb ask "продолжи тему" --continue sb-20260101T120000Z
```

Опции: `--model`, `--web` (разрешить web-тулы), `--continue SESSION` (история сессии).

Модели по умолчанию: Справочник берёт `models.handbook` (иначе `models.decision`), Майнтенер берёт `models.maintainer` (иначе `models.tools`). Переопределение: `LOCAL_HANDBOOK_MODEL`, `LOCAL_MAINTAINER_MODEL` или `--model`.

### Maintainer — ремонт с подтверждением

```bash
sb maintain "откати сломанные заметки за последний час"
```

Агент сначала смотрит статус, ревизии и отчёты, затем строит **план** записей. Запись в vault выполняется только после подтверждения в TTY (`Apply these N changes? [y/N]`). В неинтерактивном режиме запись только с флагом `--yes`.

```bash
sb maintain "верни заметку Ideas/foo.md" --yes   # для скриптов, stdin не TTY
```

### Чтение заметки без LLM

```bash
sb read Ideas/foo.md
sb read Ideas/foo          # без .md попробует Ideas/foo.md
sb read Ideas/foo --full   # без лимита ~400 строк
```

Путь относительно корня vault (как в строке `Paths:` у `ask`). За пределы vault (`..`) не выходит; защищённые папки читать можно. В TTY — Markdown и строка метаданных из YAML; с `NO_COLOR` — plain text.

### Активные пайплайны

```bash
sb agents
sb agents --watch   # обновление каждые 2 с в TTY (Ctrl-C — выход 0)
```

Список живых `.pid` в `Wiki/_machine/`, устаревшие файлы отдельно, хвост `status.log` (5 строк). Блокировки GPU не берёт.

В режиме `--watch` (TTY): колонки по живым локам (до 4) с последними строками `llm-usage.jsonl`, панели Plan и Broker (`model-broker-queue.json`), хвост `orchestrate_hybrid.log`. Без watch: строка `plan: step i/n …` и `broker active_model=…`.

### Hybrid checklist

```bash
sb plan
sb plan --watch
```

Читает `Raw/_machine/hybrid-checklist.json` (только чтение). Показывает task, plan_id, active и шаги `[x] [~] [ ] [!]`. Для `in_progress` / `failed` — evidence под строкой. Если нет активного плана: `no active plan`.

### Шум логов и `--verbose`

По умолчанию `sb` глушит INFO/WARNING от `httpx`, `huggingface_hub`, `sentence_transformers`, `transformers` и отключает progress bars HF (`HF_HUB_DISABLE_PROGRESS_BARS=1`, …). Для отладки: `sb --verbose vault-rag-search …` или любая агентская команда с `--verbose`.

### Интерактивный чат (TTY)

```bash
sb
```

По умолчанию Handbook; одна сессия на запуск (`sb-<timestamp>`). Слэш-команды:

| Команда | Действие |
|---|---|
| `/help` | Список команд |
| `/ask <вопрос>` | Разовый вопрос Handbook |
| `/maintain <фраза>` | Maintainer |
| `/read <путь>` | Печать заметки |
| `/plan` | Hybrid checklist |
| `/agents` | PID-локи пайплайнов |
| `/status` | JSON health |
| `/rag <запрос>` | Топ-5 RAG-хитов |
| `/model [id]` | Показать или сменить модель |
| `/new` | Новая session id |
| `/quit` | Выход |

Строка, начинающаяся с известной команды `second_brainctl`, уходит в операторский режим (например `maintain-revisions --limit 5`).

## Операторские команды

Любая команда из `second_brainctl` работает как `sb <команда> …` с теми же аргументами:

```bash
sb status
sb maintain-revisions --limit 20 --vault-root /path/to/vault
sb vault-rag-search --q "kubernetes homelab"
```

## Plain-режим и `NO_COLOR`

Если задан `NO_COLOR` или stdout не TTY: без спиннера, без ANSI, ответ текстом. Удобно для логов и CI.

## Примеры

```bash
NO_COLOR=1 sb ask "что такое PARA?"
NO_COLOR=1 sb maintain "покажи битые wiki-страницы"    # план без записи
sb graph-lint --vault-root "$SECOND_BRAIN_VAULT"
```

См. также: [getting-started.md](getting-started.md), [configuration.md](configuration.md).
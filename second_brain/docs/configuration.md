# Конфигурация

Два слоя настроек. Их не смешивают:

| Слой | Файл | Что хранить |
|---|---|---|
| Секреты и пути | `.env` | API-ключи, URL серверов, абсолютный путь к vault |
| Поведение агентов | `config/second_brain.yaml` | Модели по ролям, тулы, `max_steps`, тематические разделы |

Приоритет при чтении: **переменная окружения → YAML → нейтральный fallback в коде**.

Стартовые шаблоны: `.env.example` и `config/second_brain.example.yaml`.

Путь к YAML переопределяется через `SECOND_BRAIN_CONFIG` (по умолчанию ищется `./config/second_brain.yaml` рядом с пакетом).

---

## `.env` — секреты, URL, пути

### Провайдер LLM

| Переменная | Назначение |
|---|---|
| `LLM_BASE_URL` | Основной OpenAI-совместимый `/v1` endpoint |
| `LLM_API_KEY` | Ключ провайдера (для локальных часто пустой) |
| `OMLX_BASE_URL` | Алиас того же URL (полная обратная совместимость) |
| `OMLX_API_KEY` | Алиас ключа |
| `OMLX_BASE_URL_FALLBACK` | Запасной URL (опционально) |
| `OMLX_API_PROBE_TTL_SEC` | TTL зонда `/models` (сек) |
| `OMLX_API_BASE_FORCE` | `primary` \| `fallback` — принудительный выбор базы |

Достаточно заполнить либо `LLM_*`, либо `OMLX_*` — они взаимозаменяемы.

### Vault / Obsidian

| Переменная | Назначение |
|---|---|
| `SECOND_BRAIN_VAULT` | Абсолютный путь к корню Obsidian vault |
| `OBSIDIAN_REST` | `0` выключает Local REST API; чтение и запись идут по файлам vault |
| `OBSIDIAN_API_KEY` | Ключ Local REST API, нужен только при `vault.obsidian.rest: true` |
| `OBSIDIAN_PROTOCOL` / `OBSIDIAN_HOST` / `OBSIDIAN_PORT` | Сборка базового URL |
| `OBSIDIAN_API_URL` | Полный URL REST (если задан явно) |
| `VAULT_RAG_DB` | Путь к SQLite гибридного индекса |
| `VAULT_RAG_EMBED_BACKEND` | `st` \| `omlx` \| `auto` |
| `VAULT_RAG_EMBED_MODEL` | Имя модели эмбеддингов |
| `SEARXNG_URL` | SearXNG для `web_search` |

Имена конкретных LLM **не** обязаны жить в `.env`: их место — секция `models` в YAML. Env-переопределения ролей (`LOCAL_DECISION_MODEL` и т.п.) остаются для совместимости, но для open-source предпочтителен YAML.

### Харнес / hybrid / incoming (тонкая настройка)

| Переменная | Заметки |
|---|---|
| `SECOND_BRAIN_HEADROOM` | `1` — сжатие Headroom |
| `SECOND_BRAIN_HEADROOM_MODEL_LIMIT` | Лимит токенов для compress |
| `SECOND_BRAIN_HEADROOM_MODE` | `agent` \| `chat` |
| `HEADROOM_OFFLINE` | `1` — без сетевых загрузок Headroom |
| `HYBRID_MAX_CYCLES` | Потолок циклов планировщика |
| `HYBRID_MAX_FILES` / `HYBRID_MAX_ITEMS` | Размеры батчей |
| `HYBRID_PLANNER_AGENT_STEPS` | Бюджет шагов планировщика (если не задан в YAML) |
| `SECOND_BRAIN_INCOMING_CONVERT` | `1` — автоконверт в начале curate/hybrid |
| `INCOMING_PDF_USE_VLM` / `INCOMING_PDF_FORCE_VLM` | VLM-fallback для PDF |
| `INCOMING_PDF_VISION_MIN_CHARS` | Порог «силы» текста на страницу |
| `DECISIONS_ENABLED` / `DECISIONS_MODEL` / `DECISIONS_MODE` | Классификатор Decisions на llama-swap (`models.decisions`, секция `decisions:`; `systemone` по умолчанию, `chat_completions` — буквенный протокол). Старые `JEV_*` читаются как алиасы |
| `DECISIONS_RERANK` / `decisions.rerank_enabled` | Реранк vault_rag + фильтр SearXNG |
| `DECISIONS_BASE_URL` / `DECISIONS_API_KEY` | `/v1/systemone` (по умолчанию `{LLM_BASE_URL}/systemone`); ключ = `LLM_API_KEY` |
| `SECOND_BRAIN_SLOT_WATCHDOG_SEC` | Через сколько секунд без прогресса slot watchdog выгружает модель (default 600, `0` — выкл) |
| `LOCAL_STT_MODEL` / `LOCAL_STT_LANG` / `LOCAL_STT_PROMPT` | Перекрытие YAML `models.stt` / `audio.*` |
| `LOCAL_AUDIO_BASE_URL` / `LOCAL_AUDIO_API_KEY` | Отдельный endpoint для `/audio/transcriptions` |
| `VAULT_RAG_VEC_INDEX` | `bruteforce` (default) \| `faiss_ivf` |
| `VAULT_RAG_FAISS_*` | `NLIST` / `NPROBE` / `MIN_VECTORS` для IVF |
| `PROVIDER_OUTAGE_*` | Burst/dormant: `BURST_ROUNDS`, `DORMANT_PING_SEC`, `NET_MIN_OK` |

---

## `config/second_brain.yaml` — модели, тулы, шаги

Типичная структура (см. `second_brain.example.yaml`):

```yaml
provider:
  swap_manage_vram: true   # зарезервирован: пакет его сейчас не читает
  probe_ttl_sec: 300
  outage_burst_rounds: 4
  outage_burst_sleep_sec: 20
  outage_dormant_ping_sec: 300
  outage_fail_streak_to_dormant: 2
  outage_net_min_ok: 2

models:
  decision: your-large-model
  tools: your-fast-model      # может совпадать с decision
  vision: your-vlm-model
  coder: your-coder-model
  stt: Qwen3-ASR-1.7B-8bit   # или whisper-large-v3 / другая ASR на /audio/transcriptions
  embeddings:
    backend: st
    model: sentence-transformers/all-MiniLM-L6-v2

audio:
  # base_url: http://127.0.0.1:8000/v1   # опционально; иначе LLM/VLM base
  language: Russian

vault:
  rag:
    vec_index: bruteforce   # или faiss_ivf (+ pip install faiss-cpu; e-means centroids)
    faiss_min_vectors: 512

harness:
  headroom_enabled: true
  headroom_mode: agent
  headroom_model_limit: 200000
  history_enabled: true
  allow_delegate: true       # delegate на роль tools

pipelines:
  chat_slots: 3             # потолок слотов; реальный параллелизм режется по chars и unified KV
  chat_slot_max_chars: 80000
  chat_slot_kv_tokens: 0    # 0 = 85% от harness.headroom_model_limit
  curate_decide:
    max_steps: 16
    max_tokens: 4096          # JSON-плану хватает; промпт decide < 25k символов
    timeout_sec: 1500         # верхняя граница; вызов считается по размеру промпта
    tools: [vault_rag, obsidian_search, web_search, fetch_url]
  curate_research:
    max_steps: 4              # вызовов тулов на шард; карточки закрывают вердикт
    max_tokens: 640           # decode хода с тулами; харнес не поднимает выше запрошенного
    max_parallel_tools: 4     # потолок параллельных тулов за ход
    max_candidates_per_shard: 10
    parallel_shards: 0        # 0 = до chat_slots, динамически по chat_slot_max_chars и KV
    timeout_sec: 3600         # потолок шарда; код поднимает пол по 3-wide prefill 30 tok/s и decode 7 tok/s
    final_max_tokens: 1536    # финальный ход без тулов, reasoning off
    final_timeout_sec: 180    # пол; фактический таймаут считается по размеру промпта
  curate_write:
    max_steps: 6
    timeout_sec: 1800         # верхняя граница; вызов считается по размеру промпта
    tools: [vault_rag, obsidian_get, obsidian_put]
  wiki_write:
    max_steps: 10
    tools: [vault_rag, obsidian_get, obsidian_put, vault_grep]
  thought_write:
    max_steps: 10
    tools: [vault_rag, obsidian_get, obsidian_put]
  hybrid_planner:
    max_steps: 8
    tools: [vault_rag, obsidian_search]

vault:
  # families = тематические разделы vault (Areas/Resources), корневые папки вроде Homelab/
  families:
    - AI
    - Homelab
    - Work-Dev
    - Startups
    - Projects
    - Knowledge
    - Ideas
    - Personal
    - Finance
    - Health
    - Media
    - Entertainment
  protected_folders:
    - Важно
  incoming_convert:
    use_vlm: true
```

`vault.families` — список **тематических разделов** (корневых папок). В терминах PARA это ближе к Areas / Resources, не к «семьям». Ключ `families` в YAML сохранён для совместимости с полем frontmatter `family:`.

Подстройте `tools` и `max_steps` под свою задачу: меньше шагов — быстрее и дешевле; больше — глубже обход vault/web.

Таймауты вызовов `curate_decide` и `curate_write` считаются по оценке токенов промпта (~30 tok/s prefill) и `max_tokens` (~25 tok/s decode). Slot watchdog (`harness.slot_watchdog_stuck_sec` / `SECOND_BRAIN_SLOT_WATCHDOG_SEC`) снимает только зависшие слоты и не ограничивает клиентский таймаут; явный `ceiling` / `timeout_sec` в YAML остаётся верхней границей. Подробнее — [curation.md](curation.md#сбои-провайдера).

---

## Профили провайдеров

### Вариант А: Ollama / LM Studio (локально)

`.env`:

```bash
LLM_BASE_URL=http://127.0.0.1:11434/v1   # Ollama
# LLM_BASE_URL=http://127.0.0.1:1234/v1  # LM Studio
LLM_API_KEY=
SECOND_BRAIN_VAULT=~/SecondBrainVault
```

В YAML укажите id моделей так, как их видит провайдер (`ollama list` / UI LM Studio). Можно поставить одну и ту же модель на `decision` и `tools`.

Для одной модели на всё:

```yaml
models:
  decision: llama3.1:8b
  tools: llama3.1:8b
  vision: llava:7b
provider:
  swap_manage_vram: true
```

### Вариант Б: llama-swap / vLLM (GPU с ротацией весов)

`.env` указывает на ваш `/v1` endpoint. В YAML:

```yaml
provider:
  swap_manage_vram: true
models:
  decision: large-synth-model
  tools: fast-agent-model
  vision: vl-model
```

**ModelBroker** сериализует фазы (флаг `swap_manage_vram` на это не влияет): не держит одновременно decision и tools в VRAM, ротирует веса между стадиями пайплайна и позволяет mid-batch делегирование на роль `tools` без сброса очереди.

### Вариант В: OpenRouter / OpenAI / облако

```bash
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=sk-or-...
# или https://api.openai.com/v1 + sk-...
```

```yaml
provider:
  swap_manage_vram: false
models:
  decision: openai/gpt-4.1
  tools: openai/gpt-4.1-mini
  vision: openai/gpt-4.1
```

Облаку не нужна ротация VRAM — брокер работает как обычный маршрутизатор ролей.

---

## Настройка тулов и бюджета шагов

1. Откройте `config/second_brain.yaml` → секция `pipelines.<имя>`.
2. `max_steps` — сколько вызовов тулов до мягкого приземления.
3. `tools` — белый список имён инструментов для этого пайплайна.
4. Уберите веб-тулы, если нет SearXNG; уберите `obsidian_*`, если работаете только с ФС (не рекомендуется для UI Obsidian).

После исчерпания `max_steps` харнес запрещает вызовы тулов (`tool_choice="none"`) и просит финальный ответ. Агенту с заданным результатом (`target_note`, обязательные заголовки, формат) landing требует сам результат, а не отчёт о работе — см. [harness.md](harness.md#soft-landing).

## Калькулятор токенов (`token_budget`)

Секция `token_budget` в `config/second_brain.yaml` задаёт, сколько токенов на выходе получает заметка:

- `options` — допустимые значения `max_tokens` (добавляйте варианты для более длинных заметок).
- `max_output_cap` — потолок; env `SECOND_BRAIN_MAX_OUTPUT_TOKENS` переопределяет.
- `weights` — вклад источников, символов, блоков кода, URL и RAG-хитов в score.
- `tiers` — пороги `min_score` / `min_sources` / `min_code_blocks` / `min_code_lines`; tier подходит, если выполнен любой порог, tier без порогов — база. Побеждает самый высокий подходящий.

Результат подгоняется под `options` и `max_output_cap`. Пайплайн `wiki_write` пересчитывает бюджет под размер собранного контекста, но не ниже `pipelines.wiki_write.max_tokens`. Модель может сама вызвать тул `token_budget_calc` (он включён в `curate_write`, `wiki_write`, `thought_write`).

Тул `python_calc` выполняет Python в изолированном venv (только stdlib), путь `Raw/_machine/calc-venv` или env `SECOND_BRAIN_CALC_VENV`; создаётся при первом вызове.

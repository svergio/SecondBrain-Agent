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
| `OBSIDIAN_API_KEY` | Ключ Local REST API |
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
| `DECISIONS_ENABLED` / `DECISIONS_MODEL` / `DECISIONS_MODE` | Decision-модель на llama-swap (`systemone` по умолчанию; `chat_completions` — legacy letter) |
| `DECISIONS_RERANK` / `decisions.rerank_enabled` | Реранк vault_rag + фильтр SearXNG |
| `DECISIONS_BASE_URL` / `DECISIONS_API_KEY` | `/v1/systemone` (по умолчанию `{LLM_BASE_URL}/systemone`); ключ = `LLM_API_KEY` |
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
  curate_decide:
    max_steps: 6
    max_tokens: 8192
    tools: [vault_rag, obsidian_search, web_search, fetch_url]
  curate_write:
    max_steps: 8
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
2. `max_steps` — сколько раундов tool_calls до мягкого приземления.
3. `tools` — белый список имён инструментов для этого пайплайна.
4. Уберите веб-тулы, если нет SearXNG; уберите `obsidian_*`, если работаете только с ФС (не рекомендуется для UI Obsidian).

После исчерпания `max_steps` харнес отключает `tools` и просит финальный ответ по уже полученным `ToolMessage` — см. [architecture.md](architecture.md).

## Калькулятор токенов (`token_budget`)

Секция `token_budget` в `config/second_brain.yaml` задаёт, сколько токенов на выходе получает заметка:

- `options` — допустимые значения `max_tokens` (добавляйте варианты для более длинных заметок).
- `max_output_cap` — потолок; env `SECOND_BRAIN_MAX_OUTPUT_TOKENS` переопределяет.
- `weights` — вклад источников, символов, блоков кода, URL и RAG-хитов в score.
- `tiers` — пороги `min_score` / `min_sources` / `min_code_blocks` / `min_code_lines`; tier подходит, если выполнен любой порог, tier без порогов — база. Побеждает самый высокий подходящий.

Результат подгоняется под `options` и `max_output_cap`. Пайплайн `wiki_write` пересчитывает бюджет под размер собранного контекста, но не ниже `pipelines.wiki_write.max_tokens`. Модель может сама вызвать тул `token_budget_calc` (он включён в `curate_write`, `wiki_write`, `thought_write`).

Тул `python_calc` выполняет Python в изолированном venv (только stdlib), путь `Raw/_machine/calc-venv` или env `SECOND_BRAIN_CALC_VENV`; создаётся при первом вызове.

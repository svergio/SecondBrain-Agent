# Архитектура

Agent loop / middleware / sessions: **[harness.md](harness.md)**.

```mermaid
flowchart TB
  incoming[Raw/incoming PDF DOCX] --> convert[incoming-convert]
  convert --> rawMd[Raw/*.md]
  screens[Скриншоты Raw] --> vlm[vlm-ingest]
  vlm --> rawMd
  rawMd --> curate[curate-raw]
  curate --> decide["curate-decide (роль decision)"]
  decide --> toolsPrep["prep / бюджеты (роль tools)"]
  toolsPrep --> synth["синтез заметок (роль decision)"]
  synth --> sections[Заметки тематических разделов]
  sections --> wiki[wiki-search extract write link audit]
  sections --> thought[thought-prepare apply batch]
  wiki --> vaultRag[vault_rag FTS plus embeddings]
  thought --> vaultRag
  hybrid["orchestrate-hybrid (роль decision)"] --> curate
  hybrid --> wiki
  hybrid --> thought
  hybrid --> convert
  harness[LangGraph harness Headroom session] --> decide
  harness --> wiki
  harness --> thought
  broker[ModelBroker role routing] --> harness
  decisions[Decisions classifier optional] --> wiki
```

Конфиг загружается из `.env` + `config/second_brain.yaml` → `second_brain/config.py` → брокер, харнес и пайплайны.

## Boundary

Telegram принадлежит внешнему оркестратору (Clendarbot / reminders-bot): голос и reminders — на его стороне. SecondBrain — knowledge harness без long-poll бота; принимает уже текст или файлы через `query`, запись в `Raw/inbox/`, либо `audio-ingest`.

## Слои

1. **CLI** — `scripts/second_brainctl.py`: белый список команд пайплайнов.
2. **Харнес** — `second_brain.harness.run_agent_loop`: LangGraph-агент, middleware (ToolBudget / Headroom / doom-loop), сессии, continuation. Детали: [harness.md](harness.md).
3. **ModelBroker** — работает с model id (роли `decision` / `tools` резолвятся в `config.py`); сериализует фазы по моделям и ротирует веса, когда id различаются. Подробнее: [model-broker.md](model-broker.md).
4. **Пайплайны** — curation, wiki, thought, VLM, incoming convert, hybrid-планировщик, promote/graph/hubs.
5. **Vault I/O** — файлы vault напрямую; Obsidian Local REST только при `vault.obsidian.rest: true`. `Raw/_machine` и `Wiki/_machine` всегда на файловой системе.
6. **Поиск** — `vault_rag`: FTS5 + эмбеддинги (default brute-force cosine; опционально FAISS IVF с центроидами **e-means**).
7. **Provider health** — при outage hybrid: burst-ретраи → dormant с редкими ping; классификация `internet_down` vs `models_unreachable` через 5 публичных хостов.

## ReAct-цикл тулов

Харнес устроен так, чтобы модель **получала ответы инструментов обратно в контекст**, а не теряла их при обрыве по recursion limit.

```mermaid
flowchart LR
  userTask[Задача плюс grounding] --> llmCall[LLM с tools]
  llmCall -->|"tool_calls при step <= max_steps"| runTool[Исполнение тула]
  runTool -->|ToolMessage в контекст| compress[Headroom middleware]
  compress --> llmCall
  llmCall -->|"step > max_steps"| finalCall["Финальный вызов LLM tool_choice=none"]
  finalCall --> answer[Финальный JSON или Markdown]
```

### Что происходит на каждом шаге

1. Модель видит системный промпт, vault grounding, историю сессии и список разрешённых `tools` (из YAML пайплайна).
2. Если в ответе есть `tool_calls`, харнес исполняет тулы и добавляет `ToolMessage` с `tool_call_id` — результат возвращается в контекст следующего хода.
3. `HeadroomCompressMiddleware` при необходимости сжимает длинный диалог, сохраняя связку `tool_calls` ↔ `ToolMessage`.
4. Пока счётчик раундов `< max_steps`, модель свободно вызывает инструменты.
5. Когда бюджет исчерпан, харнес делает **мягкое приземление**:
   - оставляет схемы тулов, но ставит `tool_choice="none"` (KV-префикс не сбрасывается);
   - добавляет landing-сообщение: агенту с заданным результатом (заметка с обязательными секциями, формат ответа) — выдать сам результат, остальным — ответ по уже полученным `ToolMessage` ([harness.md](harness.md#soft-landing));
   - модель синтезирует JSON/Markdown вместо падения с `RecursionError`.

Так устроены `curate-decide`, wiki/thought write, query и hybrid-планировщик.

### Типичные бюджеты шагов

Значения по умолчанию задаются в `config/second_brain.yaml` (секция `pipelines`); env может переопределять отдельные лимиты.

| Контекст | Ориентир `max_steps` | Заметки |
|---|---|---|
| `curate_research` | 4 на шард (≤10 кандидатов, до 3600 с) | роль `tools` собирает digest `NOISE / MERGE / KEEP` |
| `curate_decide` | 16 | JSON-план по digest и подсказкам Decisions |
| `curate_write` | 6 | синтез заметки; гейт записи перед удалением Raw |
| wiki / thought write | 8–10 | vault tools + проверка ссылок |
| hybrid planner | 6–8 | один whitelisted CLI-шаг за цикл |
| query | до 10 | опциональный web |

## ModelBroker

Три архитектурные роли (id моделей — из YAML / env):

| Роль | Примеры использования |
|---|---|
| `decision` | hybrid outer plan, decide, синтез заметок разделов, wiki draft |
| `tools` | тяжёлые обходы тулов (Inkling hands), mid-batch делегирование, web/vault recon |
| `vision` | `vlm-ingest`, слабый текст PDF |

Брокер:

- держит одну активную фазу и ротирует веса `decision` ↔ `tools`, если у ролей разные model id (при одной модели ротации нет);
- флаг `provider.swap_manage_vram` сейчас пакетом не читается и на поведение не влияет;
- позволяет mid-batch делегирование на роль `tools` без сброса очереди curation.

## Headroom

In-process сжатие контекста (`headroom-ai`) через `HeadroomCompressMiddleware`:

- включается `harness.headroom_enabled` / `SECOND_BRAIN_HEADROOM`;
- `HEADROOM_OFFLINE=1` — без сетевых загрузок моделей сжатия;
- лимит токенов — `harness.headroom_model_limit` / `SECOND_BRAIN_HEADROOM_MODEL_LIMIT`;
- режим — `agent` или `chat`.

Сжатие не выкидывает «осиротевшие» tool-ответы: связка `AIMessage(tool_calls)` → `ToolMessage` остаётся валидной.

## Сессии

`agent_session`: JSONL-история по `session_id` (например `curate-decide-…`, `wiki-write-…`).

- при `harness.history_enabled` предыдущие ходы подмешиваются в новый цикл;
- каждый завершённый turn дописывается в сессию;
- grounding (`vault_grounding.prepend_grounding`) добавляет снимок vault/`_HOME` перед задачей.

Machine-логи hybrid/curate лежат под `Raw/_machine/`.

## Ключевые потоки

### curate-raw

1. Опционально `incoming-convert`, если включён в YAML/`SECOND_BRAIN_INCOMING_CONVERT`.
2. Каталог кандидатов из Raw и pre-triage классификатором Decisions.
3. `curate-research`: карточки Raw с диска, шарды не больше `chat_slots` на роли `tools` → digest `NOISE / MERGE / KEEP` в `Raw/_machine/research-digest.md`.
4. `curate-decide` на роли `decision` → JSON-план; oneshot-fallback, если цикл сорвался.
5. Стадия prep (удаление шума, RAG связей, бюджеты).
6. Синтез заметок на роли `decision`. Raw удаляется только за заметкой, прошедшей гейт записи, и только со снимком в `revisions`.

Контракт записи, защита секретов, бюджет research и `curate-repair`: [curation.md](curation.md).

### incoming-convert

`Raw/incoming/*.{pdf,docx}` → markdown в `Raw/` → исходник в `Raw/incoming/_processed/`.

- PDF: pymupdf4llm (tier-1); слабый текст → роль `vision`.
- DOCX: `python-docx` (параграфы / таблицы).

Флаги `INCOMING_PDF_*` и секция `vault.incoming_convert` — см. [configuration.md](configuration.md).

### hybrid-оркестратор

Планировщик на роли `decision` (Qwen) выбирает один whitelisted CLI-шаг за цикл по снимку vault (+ опциональный vision peek). Внутри шага роль `tools` (Inkling) делает tool/web hands; Decisions валидирует где включено. Повтор до idle / `HYBRID_MAX_CYCLES`.

### wiki / thought

Агентные циклы с vault-тулами. Wiki-путь может проходить Decisions-гейт и проверку ссылок перед `obsidian_put`.

### Parallel same-model chat (`chat_slots`)

MainW llama-server может держать N concurrent `/v1/chat/completions` на одной загруженной модели (`-np`). В коде:

- `SECOND_BRAIN_CHAT_SLOTS` / `pipelines.chat_slots` (default 3) — потолок параллельных слотов одной модели (curate research и PHASE3, wiki inkling prep и drafts); реальный параллелизм взвешивается по сумме символов промптов (`chat_slot_max_chars`, default 80k) и бюджету `--kv-unified` (`chat_slot_kv_tokens`, default 85% от `headroom_model_limit`).
- Смена модели (`ModelBroker.rotate_to`, Decisions, inkling) — exclusive: ждёт drain всех chat-слотов.
- `obsidian_put` и shared state — `vault_write_lock`.
- При `chat_slots > 1` `wiki-write` делает одну ротацию на Inkling для параллельного сбора веб-досье и одну ротацию обратно на Qwen для черновиков.

### family-review

Ревью атомарных заметок в папках семей (не Wiki): triage → миграция между семьями с рерайтом `[[wikilinks]]` и снапшотами в `Raw/_machine/revisions/` → self-heal слабых/битых заметок по скиллу `obsidian-markdown` → опциональный `{Family}/_Map.canvas` по скиллу `json-canvas` (LLM решает, нужен ли map). Команда CLI / hybrid: `family-review`.

### Decision classifier (Nemotron / systemone)

Локальный decision-классификатор (Nemotron Decision 8B и аналоги) на слоте `models.decisions` через llama-swap **`/v1/systemone`** (native choice/score/noul + probabilities). Фазово через `ModelBroker.run_decisions_batch`, чтобы не выгружать Qwen/Inkling mid-ReAct. Контекст слота обычно **8192** токенов — pre-triage режет чанки.

Используется для: wiki quality gate + link verify, wiki candidate triage, curate-raw pre-triage, intake family route, family-review hints, реранк `vault_rag` и фильтрация SearXNG. Legacy letter protocol (`DECISIONS_MODE=chat_completions`) оставлен только как fallback.

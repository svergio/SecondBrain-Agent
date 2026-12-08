# Архитектура

```mermaid
flowchart TB
  incoming[Raw/incoming PDF DOCX] --> convert[incoming-convert]
  convert --> rawMd[Raw/*.md]
  screens[Скриншоты Raw] --> vlm[vlm-ingest]
  vlm --> rawMd
  rawMd --> curate[curate-raw]
  curate --> decide[curate-decide qwen4]
  decide --> inkling[inkling prep budgets]
  inkling --> synth[qwen4 synthesize notes]
  synth --> families[Заметки семейств]
  families --> wiki[wiki-search extract write link audit]
  families --> thought[thought-prepare apply batch]
  wiki --> vaultRag[vault_rag FTS plus embeddings]
  thought --> vaultRag
  hybrid[orchestrate-hybrid inkling planner] --> curate
  hybrid --> wiki
  hybrid --> thought
  hybrid --> convert
  harness[LangGraph harness Headroom session] --> decide
  harness --> wiki
  harness --> thought
  broker[ModelBroker MainW] --> harness
  jev[JEV Choice Score Noul] --> wiki
```

## Слои

1. **CLI** — `scripts/second_brainctl.py` белый список команд пайплайнов.
2. **Харнес** — `second_brain.harness.run_agent_loop`: LangGraph-агент, Headroom middleware, история сессий, опциональный `delegate_to_inkling`.
3. **ModelBroker** — сериализация MainW llama-swap; ротация decision ↔ tools; mid-batch делегирование без потери очереди.
4. **Пайплайны** — curation, wiki, thought, VLM, incoming convert, hybrid-планировщик, promote/graph/hubs.
5. **Vault I/O** — Obsidian Local REST для заметок; файловая система для `Raw/_machine` и `Wiki/_machine` (метрики, локи).
6. **Поиск** — `vault_rag` гибридный индекс по семействам + Wiki + distilled Raw.

## ReAct-цикл тулов (как в Cursor / OpenCode)

Харнес устроен так, чтобы модель **получала ответы инструментов обратно в контекст**, а не теряла их при обрыве по recursion limit.

```mermaid
flowchart LR
  userTask[Задача плюс grounding] --> llmCall[LLM с tools]
  llmCall -->|"tool_calls при step <= max_steps"| runTool[Исполнение тула]
  runTool -->|ToolMessage в контекст| compress[Headroom middleware]
  compress --> llmCall
  llmCall -->|"step > max_steps"| finalCall["Финальный вызов LLM tools=[]"]
  finalCall --> answer[Финальный JSON или Markdown]
```

### Что происходит на каждом шаге

1. Модель видит системный промпт, vault grounding, историю сессии и список разрешённых `tools`.
2. Если в ответе есть `tool_calls`, харнес исполняет тулы (`vault_rag`, `obsidian_search`, `web_search`, …) и добавляет в историю `ToolMessage` с `tool_call_id` — результат **возвращается в контекст** следующего хода LLM.
3. `HeadroomCompressMiddleware` при необходимости сжимает длинный диалог, сохраняя связку `tool_calls` ↔ `ToolMessage`.
4. Пока счётчик раундов тулов `< max_steps`, модель свободно вызывает инструменты.
5. Когда бюджет исчерпан (`step >= max_steps`), харнес делает **мягкое приземление**:
   - передаёт в модель `tools=[]` (новые вызовы недоступны);
   - добавляет системную/человеческую подсказку в духе: *«Бюджет вызовов инструментов исчерпан. На основе уже полученных ToolMessage сформируй финальный ответ без вызова тулов»*;
   - модель синтезирует ответ (JSON/Markdown) по собранным данным вместо падения с `RecursionError`.

Так устроены агентные циклы `curate-decide`, wiki/thought write, query и hybrid-планировщик: тулы работают до лимита шагов, затем принудительный финальный ответ.

### Типичные бюджеты шагов

| Контекст | Ориентир `max_steps` | Заметки |
|---|---|---|
| `curate-decide` | 6–8 | RAG + поиск по vault + при необходимости `web_search` / `fetch_url` |
| wiki / thought write | 8–10 | vault tools + проверка ссылок |
| hybrid planner (inkling) | из `HYBRID_PLANNER_AGENT_STEPS` | один whitelisted CLI-шаг за цикл |
| query | до 10 | опциональный web |

## ModelBroker

Три роли на MainW:

| Роль | Модель | Примеры |
|---|---|---|
| Decision | `qwen4-35b-iq2` | decide, синтез семейных заметок, wiki draft |
| Tools / planner | `inkling-2-mini` | тяжёлые обходы тулов, hybrid plan, `delegate_to_inkling` |
| Vision | `qwen25-vl-7b` | `vlm-ingest`, слабый текст PDF |

Брокер:

- держит одну активную GPU-фазу за раз (swap cooldown);
- ротирует веса decision ↔ tools между стадиями пайплайна;
- позволяет mid-batch `delegate_to_inkling` без сброса очереди curation.

## Headroom

In-process сжатие контекста (`headroom-ai`) через `HeadroomCompressMiddleware`:

- включается флагом `SECOND_BRAIN_HEADROOM` (по умолчанию вкл.);
- `HEADROOM_OFFLINE=1` — офлайн-режим без сетевых загрузок моделей сжатия;
- лимит токенов — `SECOND_BRAIN_HEADROOM_MODEL_LIMIT` (по умолчанию ~200k);
- режим `SECOND_BRAIN_HEADROOM_MODE`: `agent` или `chat`.

Сжатие не выкидывает «осиротевшие» tool-ответы: после compress связка `AIMessage(tool_calls)` → `ToolMessage` остаётся валидной для следующего хода модели.

## Сессии

`agent_session`: JSONL-история по `session_id` (например `curate-decide-…`, `wiki-write-…`).

- при `enable_history` предыдущие ходы подмешиваются в новый цикл;
- каждый завершённый turn дописывается в сессию;
- grounding (`vault_grounding.prepend_grounding`) добавляет снимок vault/HOME перед задачей.

Machine-логи hybrid/curate лежат под `Raw/_machine/` (traces, research jsonl).

## Ключевые потоки

### curate-raw

1. Опционально `incoming-convert`, если `SECOND_BRAIN_INCOMING_CONVERT=1`.
2. Суммаризация кандидатов из Raw.
3. `curate-decide`: агентный цикл на `qwen4` с vault RAG / search / web (бюджет ~6 шагов) → JSON-план.
4. Oneshot-fallback, если цикл сорвался.
5. Стадия inkling: бюджеты / prep.
6. Синтез заметок на qwen4; drain обработанного Raw.

### incoming-convert

`Raw/incoming/*.{pdf,docx}` → markdown в `Raw/` → исходник в `Raw/incoming/_processed/`.

- PDF: pymupdf4llm (tier-1); слабый текст → MainW vision (`qwen25-vl-7b`).
- DOCX: `python-docx` (параграфы / таблицы).

Флаги `INCOMING_PDF_*` — см. [configuration.md](configuration.md).

### hybrid-оркестратор

Inkling-планировщик выбирает один whitelisted CLI-шаг за цикл по снимку vault (+ опциональный vision peek); исполняет; повторяет до idle / `HYBRID_MAX_CYCLES`.

### wiki / thought

Агентные циклы с vault-тулами. Wiki-путь может проходить JEV-гейт и проверку ссылок перед `obsidian_put`.

### JEV

Опциональный TypeSafe Choice Score / Noul (`JEV_ENABLED=1`): оценка/гейтинг wiki-записей перед записью в хранилище. Базовый URL и ключ — `JEV_BASE_URL` / `JEV_API_KEY`.

# Harness

Точка входа агентного цикла: `second_brain.harness.run_agent_loop`.

Словарь: **harness** = один turn-based ReAct-цикл с middleware; **session** = JSONL-история; **landing** = мягкая финализация без tool-calls; **broker** = фазовая смена моделей (см. architecture).

## `run_agent_loop`

1. Собирает tools (+ optional delegate), system prompt, skills catalog.
2. Строит LangGraph-агента с middleware-стеком.
3. Считает динамический `max_tokens` от доступного room после сжатия входа.
4. Гонит агента через `stream(stream_mode="values")` и пишет `[agent-step]` сразу после каждого шага: тул с аргументами, размер результата, длину ответа.
5. При `finish_reason=length` — до N авто-продолжений со склейкой текста.

Формат лога:

```text
[agent-step] agent=curate-research step=3 tool=vault_rag args={"query": "imac target display"} thought=...
[agent-step] agent=curate-research result tool=vault_rag chars=1834
[agent-step] agent=curate-research answer chars=912 thought=...
```

### Сбой, таймаут и дедлайн

Если цикл падает (таймаут провайдера, ошибка LangGraph) или выходит за `deadline_sec`, `run_agent_loop` возвращает `ok: false` вместе с трейсом всех шагов, которые успели пройти. Вызывающий код может спасти результат из трейса; так делает research в curate-raw ([curation.md](curation.md#бюджет-research)).

`deadline_sec` ограничивает весь цикл по wall-clock и одновременно служит потолком таймаута одного HTTP-вызова. Проверка идёт между шагами.

### Why this design

Один completion не хватает для курации vault: нужны tool rounds, смена ролей и длинный синтез. Цикл отделяет *рассуждение / действие / финальный текст* и оставляет audit-trail без привязки к конкретному vendor UI.

## Middleware stack

Порядок (упрощённо):

1. **HeadroomCompressMiddleware** — in-turn GC, затем Headroom compress, затем dynamic `outputLimit`.
2. **ReasoningMiddleware** — применяет уровень, который модель выбрала тулом `set_reasoning` (`off | low | medium | high`), ко всем следующим вызовам. Включается, только если `set_reasoning` есть в `tools` пайплайна; сейчас это hybrid-планировщик (`pipelines.hybrid_planner`).
3. **ToolBudgetMiddleware** — счётчик tool-шагов + doom-loop → soft landing.
4. **UpstreamRetryMiddleware** — один повтор вызова модели на 5xx и ошибке соединения; read timeout не повторяется (см. [curation.md](curation.md#сбои-провайдера)).

### Soft landing

При `n >= max_tool_steps` или сработавшем doom-loop:

- в сообщение вставляется landing prompt;
- вызывается `tool_choice="none"`;
- **список tool schemas не очищается**.

### Why this design

Сброс `tools=[]` на финальном шаге инвалидирует KV-префикс system+tools у локальных провайдеров и заставляет заново префиллить десятки тысяч токенов. Сохранение схем + запрет вызовов даёт тот же «ответь текстом», дешевле по префиллу.

### Два режима landing

| Режим | Когда | Что просит |
|---|---|---|
| deliverable (`DELIVERABLE_LANDING_MSG`) | у агента задан `target_note`, `required_headings` или `final_format` | выдать сам результат: документ со всеми обязательными секциями или ответ в заданном формате; запрещено подводить итоги, перечислять оставшиеся задачи и просить продолжения |
| generic (`TOOL_BUDGET_LANDING_MSG`, `DOOM_LOOP_LANDING_MSG`) | у агента нет описанного результата (планировщик, query) | текстовую сводку по собранным результатам и список того, что не успели |

### Why this design

До 1.0.0 generic-сообщение получали все агенты. Writer с бюджетом 3 шага выполнял его буквально, и статус-отчёт («лимит шагов достигнут… Продолжите запрос») сохранялся как заметка. Агенту с известным результатом нужно требовать результат, а не отчёт.

### Doom-loop

Канонизация args → сигнатура `name:sha1(args)`. Три идентичных подряд или строгая альтернация A-B-A-B → landing с отдельным сообщением.

### Why this design

Жёсткий `max_steps` режет полезную разведку; детектор повторов ловит зацикливание без искусственно маленького потолка.

## Headroom + dynamic outputLimit

После Headroom:

```text
room ≈ ⌊context_limit · 0.99⌋ − ceil(input_tokens · 1.10)
max_tokens = clamp(requested, min_output, room, max_cap)
```

In-turn GC перед compress: drop дубликатов/stale tool msgs (без mid-prefix rewrite).

### Context summarize (OpenCode-style)

Если после densify/drop оценка токенов всё ещё ≥ `context_summarize_ratio` · limit (default **0.85**): LLM сжимает старые turns в одно `[Context summary]` сообщение, хвост `protect_recent` не трогает. Раз бустит KV — зато ночной multi-step не умирает на overflow. Выключается: `harness.context_summarize_enabled: false`.

### Why this design

Длинный multi-step диалог без compaction съедает room и провоцирует overflow у llama.cpp / swap. Сжатие входа держит generation budget открытым; формула room гарантирует `input + max_tokens ≲ context`. Summariзация — аварийный уровень, когда densify уже не хватает.

## Чтение больше контекста (`long_read.py`)

Основа для доков, книг и статей в Raw: модель читает больше своего окна без потери текста.

- **Fold + `recall`** (ReFold/Folio). Перед Headroom, если вход ≥ 50% лимита, старые большие `ToolMessage` (≥ 1200 символов) заменяются заглушкой `[folded #handle tool=… chars=N] начало… recall(handle="…")` до 30% лимита; хвост `protect_recent` не трогается. Полный текст лежит в LRU (600 записей) процесса, `recall(handle, offset)` отдаёт его кусками. Лог: `[fold] folded=N`.
- **`scan_docs(question, sources)`** (PARSER). Пути vault, glob (до 40 файлов) или URL режутся на куски по 12k символов с перекрытием 400 (до 60 кусков); каждый кусок читает отдельный вызов и возвращает JSON-evidence. Цитата сохраняется, только если дословно есть в куске. Ридеры идут мимо `chat_slot`, воркеров `max(1, slots − active)`.
- Модель ридера: `SECOND_BRAIN_READER_MODEL`, иначе модель вызывающего агента, иначе decision model.
- `recall` подключается к любому агенту с явным списком тулов, `scan_docs` — если среди тулов есть читающий (`obsidian_get`, `vault_rag`, `vault_grep`, `read_file`, `fetch_url`, `scrape_site`).

### Why this design

llama-swap на MainW держит одну модель в VRAM: ридер на другой модели вызвал бы ротацию на каждый `scan_docs`. Fold пересчитывается из несвёрнутой истории на каждом вызове, поэтому граница двигается пачками по `FOLD_BATCH=4` сообщения: каждый сдвиг переписывает префикс и сбрасывает KV-кэш. Без пачек граница сдвигалась на каждом шаге (50 сдвигов на 60 шагов против 19). Fold срабатывает раньше LLM-summary и обратим: заглушка ссылается на полный текст, summary — нет.

## Calculator tools

- `token_budget_calc` — считает рекомендованный `max_tokens` по статистике источников (конфиг `token_budget`); харнес просит модель вызвать его перед длинной заметкой и использовать весь бюджет.
- `python_calc` — точные вычисления в изолированном stdlib-only venv (`-I`, временный cwd, лимит времени 5–120 с, вывод до 20k символов).

## Sessions, todos, continuation

- **Sessions** (`Raw/_machine/agent_sessions/*.jsonL`) — turn history; prior reasoning может инжектиться как `[Prior reasoning]` при смене модели.
- **Todos** (`todowrite` / `todoread`) — персистентный checklist между фазами broker.
- **Continuation** — при `finish_reason=length` (до 2 раз) без повтора уже написанного текста.

На `ModelBroker.rotate_to` вызывается `gc_shared_context()` (очереди, sessions, todos, revision snapshots).

## Related

- [architecture.md](architecture.md) — слои системы, broker, пайплайны, RAG
- [configuration.md](configuration.md) — потолки `max_steps` / `max_tokens`
- [curation.md](curation.md) — гейт записи, бюджет research, повторы вызовов

# Harness

Точка входа агентного цикла: `second_brain.harness.run_agent_loop`.

Словарь: **harness** = один turn-based ReAct-цикл с middleware; **session** = JSONL-история; **landing** = мягкая финализация без tool-calls; **broker** = фазовая смена моделей (см. architecture).

## `run_agent_loop`

1. Собирает tools (+ optional delegate), system prompt, skills catalog.
2. Строит LangGraph-агента с middleware-стеком.
3. Считает динамический `max_tokens` от доступного room после сжатия входа.
4. Пишет `[agent-step]` (thought preview + tool names) в лог.
5. При `finish_reason=length` — до N авто-продолжений со склейкой текста.

### Why this design

Один completion не хватает для курации vault: нужны tool rounds, смена ролей и длинный синтез. Цикл отделяет *рассуждение / действие / финальный текст* и оставляет audit-trail без привязки к конкретному vendor UI.

## Middleware stack

Порядок (упрощённо):

1. **ToolBudgetMiddleware** — счётчик tool-шагов + doom-loop → soft landing.
2. **HeadroomCompressMiddleware** — in-turn GC, затем Headroom compress, затем dynamic `outputLimit`.

### Soft landing

При `n >= max_tool_steps` или сработавшем doom-loop:

- в сообщение вставляется landing prompt;
- вызывается `tool_choice="none"`;
- **список tool schemas не очищается**.

### Why this design

Сброс `tools=[]` на финальном шаге инвалидирует KV-префикс system+tools у локальных провайдеров и заставляет заново префиллить десятки тысяч токенов. Сохранение схем + запрет вызовов даёт тот же «ответь текстом», дешевле по префиллу.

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

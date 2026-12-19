# Model broker

Модуль `second_brain.model_broker`: фазовая очередь и смена моделей на одном llama-swap-сервере. Параллельные чаты на одной модели: `chat_slots.py`. Опрос и выгрузка моделей: `omlx_models.py`.

Словарь: **role** = имя функции выбора модели в конфиге; **phase** = пакет задач одной модели; **rotate** = смена загруженной модели; **slot** = один параллельный чат на загруженной модели.

## Роли

Брокер не знает про роли: он принимает id модели. Роль превращает в id `config.py`.

| Роль | Функция | Env | YAML |
|---|---|---|---|
| `decision` | `decision_model()` | `LOCAL_DECISION_MODEL`, `LOCAL_MINI_MODEL` | `models.decision` |
| `tools` | `agent_model()` | `LOCAL_AGENT_MODEL`, `LOCAL_TOOLS_MODEL` | `models.tools` |
| `vision` | `vision_model()` | `LOCAL_VLM_MODEL`, `OMLX_VISION_MODEL`, `MLX_VISION_MODEL` | `models.vision` |
| `stt` | `stt_model()` | `LOCAL_STT_MODEL` | `models.stt` |

В коде брокера нет ветвей для `vision` и `stt`. `vlm_ingest` кладёт задачи vision-модели в очередь как обычные. Пайплайн `audio_stt` брокер не использует. Классификатор `models.decisions` крутится фазами через `run_decisions_batch`: брокер грузит его между фазами, а не посреди ReAct-цикла.

## Очередь фаз

Состояние: `Raw/_machine/model-broker-queue.json` (запись через временный файл и замену). Поля: `active_model`, `queues`, `rotate_times`, `blip_streak`. Если файл не разобрался, сохранение блокируется, чтобы не затереть очередь.

- `enqueue(model, stage, payload)` добавляет задачу в очередь модели.
- `drain_model_queue(model, handler)` сначала вызывает `rotate_to`, затем гонит все задачи модели. Упавшая задача остаётся со статусом `failed`. При стоп-флаге остаток отбрасывается, исходный Raw не трогается.
- `run_phases([(model, handler), ...])` вызывает `drain_model_queue` для каждой модели по порядку.
- `gc_queues` убирает задачи `failed`, `done`, `deferred_stop` и старше 2 часов.

Правило: сначала полностью выгрести модель A, потом один раз перейти на B.

## Ротация и cooldown

`rotate_to(target)` отказывается (`RuntimeError`), если у активной модели остались невыполненные задачи. Помеченные `failed` чистятся сами. Флаг `allow_mid_batch=True` снимает проверку. При смене модели вызывается `gc_shared_context` (очереди, сессии, todo, снапшоты ревизий, `gc.collect`).

Дальше `switch_active_model`:

1. `GET /v1/models`: цель должна быть в списке.
2. `GET /running`: если цель уже загружена, чат не нужен.
3. Если нужна смена и `allow_swap` не задан, отказ.
4. GPU-lock, `gc_vram` выгружает остальные готовые модели, затем пауза cooldown.
5. Прогрев: опрос `/running`, при необходимости чат `ping` с задержками 0, 2, 4, 8 с (до 90 с). Повторные 5xx или офлайн-туннель прерывают попытку.

Cooldown: базовый 8 с (`vlm_ingest` и hybrid передают 20 с), для пары тяжёлых моделей (или если `gc_vram` что-то выгрузил) 20 с. Множитель по числу ротаций за час: 3-5 это x1.5, 6-9 это x2, 10 и больше это x3. Плюс бонус 15 с за каждый подряд сбой связи (до 60 с). Потолок 120 с. Тяжёлые модели: `models.heavy` или, если список пуст, id ролей `decision`, `tools`, `vision`, `decisions` без суффикса `-model`.

Вызовы к серверу лежат в `omlx_models.py`: `list_available_models` (`/v1/models`), `fetch_running_models` и `model_is_ready` (`/running`, сопоставление id по вхождению подстроки, до 3 попыток), `swap_unload_model` и `swap_load_model` (`/v1/models/{id}/unload|load`), `swap_nudge_model` (чат на 1 токен).

`run_on_model(model, fn)` делает `rotate_to`, затем `fn()`. С `allow_swap=False` вместо ротации идёт `switch_active_model` без смены.

## Остановка

Стоп-флаг ставит первый SIGTERM/SIGINT (`stop_flag.request_stop`).

- `rotate_to` проверяет флаг после валидации цели и бросает `StopRequested`: новая ротация при остановке не начинается.
- `run_decisions_batch` не возвращает родительскую модель в `finally`, если стоп уже запрошен.
- Pre-triage Decisions в curate-raw проверяет флаг между чанками и отдаёт оставшиеся строки без подсказок.
- Второй сигнал завершает процесс сразу (`os._exit(143)`), даже если идёт долгий HTTP-вызов.

### Why this design

До 1.0.0 SIGTERM посреди pre-triage запускал ещё две ротации (на классификатор и обратно), и процесс выходил только через несколько минут. Ротация на llama-swap стоит 10-60 с и сама по себе не прерывается, поэтому проверять флаг надо до неё.

## Чат-слоты и динамический бюджет

`chat_slots()`: потолок одновременных слотов одной загруженной модели (`SECOND_BRAIN_CHAT_SLOTS` / `pipelines.chat_slots`, по умолчанию 3, диапазон 1..8). Одинаковая логика работает и для роли `decision` (Qwen), и для роли `tools` (Inkling) на `--kv-unified`.

Реальный параллелизм определяется не только числом слотов, но и весом активных задач:

- `chat_slot_max_chars()` (`SECOND_BRAIN_CHAT_SLOT_MAX_CHARS` / `pipelines.chat_slot_max_chars`, по умолчанию `80 000`) — суммарный лимит символов промптов в полёте, чтобы общий prefill на одной GPU не упирался в `slot_watchdog`.
- `chat_slot_kv_tokens()` (`SECOND_BRAIN_CHAT_SLOT_KV_TOKENS` / `pipelines.chat_slot_kv_tokens`, по умолчанию `0.85 * headroom_model_limit`, т.е. `170 000` для `200 000`) — общий бюджет unified KV (`ceil(chars / 2.5) + max_tokens`).
- Первая задача при пустой очереди пускается всегда (даже если промпт больше `80 000` символов) и идёт соло. Короткие задачи по 15-25k символов идут в 2-3 потока.
- `HeadroomCompressMiddleware` на каждом шаге ReAct обновляет текущий вес слота (`update_current_slot`) и считает `available_context_tokens` за вычетом KV соседних слотов.
- `rotate_exclusive()` закрывает вход новым чатам, ждёт завершения чужих слотов (собственный слот текущего потока временно приостанавливается без self-deadlock), затем выполняет ротацию.
- `vault_write_lock()` сериализует запись в vault и общий state.

`rotate_to` всегда идёт внутри `rotate_exclusive`. В `wiki-write` при `chat_slots > 1` брокер один раз ротирует на Inkling для параллельного сбора веб-досье (с тем же бюджетом `chat_slot`), затем один раз возвращает Qwen для параллельных черновиков.

## Делегирование на роль tools

`run_inkling_delegate` ротирует на модель `tools`, запускает `run_agent_loop` и возвращается на родительскую модель. Тулы агента `delegate_to_inkling` (веб) и `vault_deep_search` (vault) появляются только при включённом делегировании и заданном брокере.

- Ровно одна `target_note` за вызов; два пути `.md` дают `TOOL_ERROR`.
- Потолок шагов: 40 (веб) и 16 (vault). Ответ короче 80 символов считается неудачей.
- Без истории, grounding и вложенного делегирования; системный промпт с `SUBAGENT_PRELOAD_DEFAULT`.
- Ротация идёт с `allow_mid_batch=True`, очередь родителя не теряется.

## Бюджет токенов

`config.calc_token_budget` считает `score = sources * per_source + chars // chars_divisor + блоки кода + строки кода + URL + RAG-хиты` (каждый член со своим весом). Затем tiers по возрастанию `tokens`: tier подходит, если выполнен любой из его порогов (`min_score`, `min_sources`, `min_code_blocks`, `min_code_lines`); tier без порогов это база. Побеждает последний подходящий. Результат: `max(tokens, floor)`, срезается `max_output_cap` и опускается до ближайшей опции не выше.

| Ключ `token_budget` | Default |
|---|---|
| `options` | 4096 ... 65536 (9 значений) |
| `max_output_cap` | 65536; env `SECOND_BRAIN_MAX_OUTPUT_TOKENS` |
| `weights` | per_source 1500, chars_divisor 30, per_code_block 500, per_code_line 10, per_url 50, per_rag_hit 100 |
| `tiers` | базовый 16384; 24576, 32768, 49152, 65536 по порогам |

Пример: 2 источника, 60000 символов, 2 блока кода, 100 строк, 4 URL, 3 RAG-хита: score 7500. Tier 24576 подходит по `min_sources: 2`, выше нет. Итог 24576.

Тул `token_budget_calc` принимает те же метрики плюс `floor` и возвращает JSON: `recommended_max_tokens`, `max_output_cap`, `options`. Для curate `decide_token_budget_with_inkling` по умолчанию возвращает `heuristic_token_budget` (тот же расчёт). При `SECOND_BRAIN_LLM_TOKEN_BUDGET=1` вариант выбирает модель `tools` (ответ подгоняется к ближайшей опции), при ошибке остаётся эвристика.

## Related

- [architecture.md](architecture.md) - роли и пайплайны
- [harness.md](harness.md) - цикл агента, `token_budget_calc` в тулах
- [configuration.md](configuration.md) - YAML `provider`, `models`, `token_budget`

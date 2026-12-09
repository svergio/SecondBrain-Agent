# Быстрый старт

1. Установите зависимости — см. [installation.md](installation.md).
2. Скопируйте `.env.example` → `.env` и задайте как минимум:
   - `LLM_BASE_URL` (или алиас `OMLX_BASE_URL`) — OpenAI-совместимый endpoint `/v1`
   - `LLM_API_KEY` / `OMLX_API_KEY` — если провайдер требует ключ (для локальных часто пусто)
   - `SECOND_BRAIN_VAULT` — абсолютный путь к Obsidian vault
   - `OBSIDIAN_API_KEY` (+ host/port) — Local REST API
3. Скопируйте `config/second_brain.example.yaml` → `config/second_brain.yaml` и укажите id моделей на ролях `decision` / `tools` / `vision` / `stt` (или одну chat-модель на text-роли; `stt` — отдельный ASR id на `/audio/transcriptions`).
4. Проверка здоровья:

```bash
python scripts/second_brainctl.py status
```

5. Конвертация PDF/DOCX из `Raw/incoming/`:

```bash
python scripts/second_brainctl.py incoming-convert
```

Аудио из той же drop-зоны (`Raw/incoming/*.{ogg,mp3,wav,…}`) → `Raw/inbox/`:

```bash
python scripts/second_brainctl.py audio-ingest
```

Telegram-бот (черновики + голос через STT + `/ask`):

```bash
./scripts/telegram_bot_agent.sh
# или: python scripts/second_brainctl.py telegram-loop
```

6. Небольшой батч курации Raw:

```bash
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
```

7. Один цикл hybrid-планировщика:

```bash
python scripts/second_brainctl.py orchestrate-hybrid --once
```

Подробнее про провайдеров и разделение `.env` / YAML — [configuration.md](configuration.md).

## Частые команды

| Команда | Назначение |
|---|---|
| `status` / `monitor` | Локи, очереди, зонд LLM-endpoint |
| `incoming-convert` | PDF/DOCX → markdown в Raw |
| `audio-ingest` / `audio-loop` | Аудио из `Raw/incoming/` → STT → `Raw/inbox/` |
| `telegram` / `telegram-loop` | Telegram: inbox + голос (STT) + `/ask` |
| `curate-raw` | Decide + синтез заметок тематических разделов |
| `vlm-ingest --path …` | Скриншот / картинка → Raw inbox |
| `thought-batch` / `thought-write` | Глубокие заметки из Raw |
| `wiki-search` / `wiki-write` / `wiki-link` / `wiki-audit` | Wiki-пайплайн |
| `vault-rag-reindex` / `vault-rag-search` | Гибридный индекс |
| `vault-rag-rebuild-vec` | Пересборка FAISS IVF (если `vec_index: faiss_ivf`) |
| `orchestrate-hybrid` | Планировщик (роль `tools`) выбирает один шаг за цикл |
| `orchestrate --apply` | Фиксированная лестница шагов |
| `promote` / `promote-queued` | Высокая уверенность → `Promotion/` |

Переопределение корня vault: `--vault-root /path`. Где поддерживается — `--dry-run`.

## Как устроен агентный ответ

Команды с ReAct-циклом (`curate-raw` decide, wiki/thought, query) вызывают тулы, кладут `ToolMessage` обратно в контекст и после `max_steps` мягко приземляют модель в финальный ответ без новых `tool_calls`. Бюджеты шагов и списки тулов настраиваются в `config/second_brain.yaml`. Подробнее — [architecture.md](architecture.md).

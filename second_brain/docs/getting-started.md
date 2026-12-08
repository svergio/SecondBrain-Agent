# Быстрый старт

1. Установите зависимости — см. [installation.md](installation.md).
2. Скопируйте `.env.example` → `.env` и задайте как минимум:
   - `OMLX_BASE_URL` — OpenAI-совместимый `/v1` на MainW
   - `SECOND_BRAIN_VAULT_ROOT` — абсолютный путь к Obsidian vault
   - `OBSIDIAN_API_URL` / `OBSIDIAN_API_KEY` — Local REST API
3. Проверка здоровья:

```bash
python scripts/second_brainctl.py status
```

4. Конвертация PDF/DOCX из `Raw/incoming/`:

```bash
python scripts/second_brainctl.py incoming-convert
```

5. Небольшой батч курации Raw:

```bash
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
```

6. Один цикл hybrid-планировщика:

```bash
python scripts/second_brainctl.py orchestrate-hybrid --once
```

## Частые команды

| Команда | Назначение |
|---|---|
| `status` / `monitor` | Локи, очереди, зонд MainW |
| `incoming-convert` | PDF/DOCX → markdown в Raw |
| `curate-raw` | Decide + синтез семейных заметок |
| `vlm-ingest --path …` | Скриншот / картинка → Raw inbox |
| `thought-batch` / `thought-write` | Глубокие заметки из Raw |
| `wiki-search` / `wiki-write` / `wiki-link` / `wiki-audit` | Wiki-пайплайн |
| `vault-rag-reindex` / `vault-rag-search` | Гибридный индекс |
| `orchestrate-hybrid` | Inkling планирует один шаг за цикл |
| `orchestrate --apply` | Фиксированная лестница 0–16 |
| `promote` / `promote-queued` | Высокая уверенность → `Promotion/` |

Переопределение корня vault: `--vault-root /path`. Где поддерживается — `--dry-run`.

## Как устроен агентный ответ

Команды с ReAct-циклом (`curate-raw` decide, wiki/thought, query) вызывают тулы, кладут `ToolMessage` обратно в контекст и после `max_steps` мягко приземляют модель в финальный ответ без новых tool_calls. Подробнее — [architecture.md](architecture.md).

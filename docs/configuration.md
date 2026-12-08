# Конфигурация

Переменные окружения (CLI также подхватывает `.env` в корне репозитория). Стартовый набор — `.env.example`.

## MainW / модели

| Переменная | По умолчанию / заметки |
|---|---|
| `OMLX_BASE_URL` | База OpenAI `/v1` на MainW |
| `OMLX_BASE_URL_FALLBACK` | Запасной URL (опционально) |
| `LOCAL_DECISION_MODEL` | `qwen4-35b-iq2` |
| `LOCAL_TOOLS_MODEL` | `inkling-2-mini` |
| `LOCAL_VISION_MODEL` / `LOCAL_VLM_MODEL` | `qwen25-vl-7b` |
| `LOCAL_VISION_VALIDATOR_MODEL` | `qwen4-35b-iq2` |

## Vault / Obsidian

| Переменная | Заметки |
|---|---|
| `SECOND_BRAIN_VAULT_ROOT` | Абсолютный путь к vault |
| `OBSIDIAN_API_URL` | База Local REST |
| `OBSIDIAN_API_KEY` | Ключ плагина |
| `VAULT_RAG_DB` | SQLite гибридного индекса |
| `VAULT_RAG_EMBED_BACKEND` | `st` \| `omlx` \| `auto` |
| `VAULT_RAG_EMBED_MODEL` | по умолчанию MiniLM |
| `SEARXNG_URL` | SearXNG для `web_search` (если используется) |

## Харнес / Headroom / hybrid

| Переменная | Заметки |
|---|---|
| `SECOND_BRAIN_HEADROOM` | `1` — сжатие контекста Headroom (вкл. по умолчанию) |
| `SECOND_BRAIN_HEADROOM_MODEL_LIMIT` | Лимит токенов для compress (~200000) |
| `SECOND_BRAIN_HEADROOM_MODE` | `agent` \| `chat` |
| `HEADROOM_OFFLINE` | `1` — офлайн Headroom без сетевых загрузок |
| `HYBRID_MAX_CYCLES` | Потолок циклов планировщика |
| `HYBRID_MAX_FILES` / `HYBRID_MAX_ITEMS` | Размеры батчей |
| `HYBRID_PLANNER_AGENT_STEPS` | Бюджет шагов агента-планировщика |
| `SECOND_BRAIN_INCOMING_CONVERT` | `1` — автоконверт в начале curate/hybrid |
| `JEV_ENABLED` | `1` — TypeSafe JEV-гейт на wiki |
| `JEV_BASE_URL` | API TypeSafe (по умолчанию systemone) |
| `JEV_API_KEY` | Ключ JEV |

Бюджет тулов в агентном цикле задаётся параметром `max_steps` вызова `run_agent_loop` (не отдельной env). После исчерпания шагов харнес отключает `tools` и просит финальный ответ по уже полученным `ToolMessage` — см. [architecture.md](architecture.md).

## Входящие PDF/DOCX

| Переменная | По умолчанию | Заметки |
|---|---|---|
| `INCOMING_PDF_USE_VLM` | `1` | VLM-fallback при слабом тексте |
| `INCOMING_PDF_FORCE_VLM` | `0` | Пропустить pymupdf4llm |
| `INCOMING_PDF_VISION_MIN_CHARS` | `50` | Порог «силы» текста на страницу |
| `INCOMING_PDF_VISION_MODEL` | id VL на MainW | Переопределение vision-модели |
| `INCOMING_PDF_WRITE_IMAGES` | `0` | Дамп картинок страниц в `Raw/.incoming_pdf_images/` |
| `INCOMING_PDF_PAGE_CHUNKS` | `0` | `page_chunks` для pymupdf4llm |

# Установка

## Требования

- ОС: macOS, Linux или Windows (WSL удобен для Docker/SearXNG)
- Python **3.11+**
- Obsidian не обязателен: vault — обычная папка с `.md`. Local REST API нужен только если включён `vault.obsidian.rest: true`
- OpenAI-совместимый LLM-endpoint (локальный или облачный)

## Python-пакеты

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Ключевые зависимости из `requirements.txt`:

| Пакет | Зачем |
|---|---|
| `langgraph`, `langchain`, `langchain-openai` | ReAct-харнес и OpenAI-клиент |
| `httpx` | HTTP к REST и провайдеру |
| `sentence-transformers`, `numpy` | Локальные эмбеддинги для `vault_rag` |
| `faiss-cpu` (опционально) | `vault.rag.vec_index: faiss_ivf` — IVF + e-means центроиды |
| GigaAM (опционально) | STT `models.stt: v4_rnnt` — локально (`pip install` из [GigaAM](https://github.com/salute-developers/GigaAM)) или OpenAI-compatible `/audio/transcriptions` |
| `headroom-ai` | Сжатие контекста в агентном цикле |
| `python-docx` | Конвертация DOCX |
| `pymupdf`, `pymupdf4llm` | Конвертация PDF → markdown |
| `PyYAML` | Загрузка `config/second_brain.yaml` |
| `mcp` | MCP-интеграции (если используете) |

## Конфиг после установки

```bash
cp .env.example .env
cp config/second_brain.example.yaml config/second_brain.yaml
```

В `.env` — URL провайдера, ключи, путь к vault. В YAML — id моделей и тулы. Пошагово: [user-setup.md](user-setup.md). Список ключей: [configuration.md](configuration.md).

## Obsidian Local REST API (опционально)

REST можно выключить. При `vault.obsidian.rest: false` second_brain читает и пишет файлы vault напрямую.

1. В YAML поставьте `vault.obsidian.rest: true`.
2. В Obsidian: Community plugins → установите **Local REST API** ([репозиторий](https://github.com/coddingtonbear/obsidian-local-rest-api)).
3. Включите плагин; выберите HTTPS (по умолчанию порт `27124`) или HTTP.
4. Скопируйте API-ключ из настроек плагина в `OBSIDIAN_API_KEY` в `.env`.
5. Укажите `OBSIDIAN_HOST` / `OBSIDIAN_PORT` / `OBSIDIAN_PROTOCOL` (или полный `OBSIDIAN_API_URL`).
6. Откройте vault, путь которого совпадает с `SECOND_BRAIN_VAULT`.

При `rest: false` или `OBSIDIAN_REST=0` агенты пишут тела заметок на ФС. Machine JSON и локи всегда на ФС под `_machine`.

## SearXNG (опционально)

Нужен для тулов `web_search`. Минимальный Docker-запуск:

```bash
docker run -d --name searxng -p 4000:8080 \
  -e SEARXNG_BASE_URL=http://127.0.0.1:4000/ \
  searxng/searxng:latest
```

В `.env`:

```bash
SEARXNG_URL=http://127.0.0.1:4000
```

Если веб-поиск не нужен — не поднимайте SearXNG и уберите `web_search` / `fetch_url` из списков `tools` в `config/second_brain.yaml` для соответствующих пайплайнов.

## Headroom

Пакет `headroom-ai` ставится из `requirements.txt`. Для офлайн-сжатия без сетевых загрузок:

```bash
export HEADROOM_OFFLINE=1
```

Флаги `SECOND_BRAIN_HEADROOM*` и секция `harness` в YAML — см. [configuration.md](configuration.md).

## Проверка

```bash
python scripts/second_brainctl.py status
PYTHONPATH=. python -c "from second_brain.pipelines.incoming_convert import convert_incoming; print('ok')"
```

Юнит-тесты (из корня репозитория, с активированным venv):

```bash
PYTHONPATH=. pytest second_brain/tests/ -q
```

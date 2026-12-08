# Установка

## Python

Рекомендуется Python 3.11+.

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Ключевые зависимости: LangGraph / LangChain OpenAI-клиент, httpx, sentence-transformers, headroom-ai, python-docx, pymupdf, pymupdf4llm.

## MainW / llama-swap

Укажите `OMLX_BASE_URL` на OpenAI-совместимый endpoint, который умеет грузить:

- `qwen4-35b-iq2` — decision / синтез
- `inkling-2-mini` — тулы и hybrid-планировщик
- `qwen25-vl-7b` — vision / VLM

Опционально: `OMLX_BASE_URL_FALLBACK` (например ngrok) как запасной URL.

ModelBroker сериализует swap весов между ролями; CLI и vault остаются на Mac.

## Obsidian

1. Установите плагин **Local REST API**; включите HTTPS или HTTP.
2. Пропишите `OBSIDIAN_API_URL` и `OBSIDIAN_API_KEY` в `.env`.
3. Откройте vault, путь которого совпадает с `SECOND_BRAIN_VAULT_ROOT`.

Агенты пишут тела заметок через REST, когда это возможно; machine JSON/локи — на ФС под `_machine`.

## Headroom

Пакет `headroom-ai` ставится из `requirements.txt`. Для офлайн-сжатия без сетевых загрузок:

```bash
export HEADROOM_OFFLINE=1
```

См. также `SECOND_BRAIN_HEADROOM` / `SECOND_BRAIN_HEADROOM_MODEL_LIMIT` в [configuration.md](configuration.md).

## Проверка

```bash
python scripts/second_brainctl.py status
PYTHONPATH=. python -c "from second_brain.pipelines.incoming_convert import convert_incoming; print('ok')"
```

Юнит-тесты (из корня репо, с активированным venv):

```bash
PYTHONPATH=. pytest second_brain/tests/test_incoming_convert.py second_brain/tests/test_agent_pipelines.py -q
```

В BibLLMsteak тот же пакет живёт в `local-llm-agent/second_brain`; CLI — `local-llm-agent/scripts/second_brainctl.py`.

# SecondBrain-Agent

Obsidian-native ReAct-харнес для личного второго мозга. Генерация идёт через **MainW** llama-swap (`OMLX_BASE_URL`); на Mac живут хранилище, CLI и гибридный FTS+embedding `vault_rag`.

## Модели (ModelBroker)

| Роль | Id по умолчанию | Зачем |
|---|---|---|
| Решение / синтез | `qwen4-35b-iq2` | `curate-decide`, синтез заметок, черновики wiki |
| Тулы / планировщик | `inkling-2-mini` | агентные циклы, hybrid-планировщик, mid-batch `delegate_to_inkling` |
| Зрение | `qwen25-vl-7b` | `vlm-ingest`, OCR слабого текста PDF в `incoming-convert` |

Брокер сериализует GPU-работу, ротирует веса между фазами и умеет делегировать mid-batch, не сбрасывая очередь.

## Что внутри

- LangGraph `create_agent` харнес с **Headroom**-сжатием в процессе, JSONL-сессиями и vault grounding
- Цикл тулов как в Cursor / OpenCode: ответы инструментов возвращаются в контекст как `ToolMessage`; после `max_steps` — мягкое приземление (`tools=[]` + финальный ответ по уже собранным результатам)
- Пайплайны: `curate-raw`, `wiki-*`, `thought-*`, `vlm-ingest`, `incoming-convert`, hybrid-оркестратор, JEV-гейт
- Инструменты: `vault_rag` / grep / Obsidian REST / web / scrape / vision / skills / `delegate_to_inkling`
- Входящие PDF/DOCX → `Raw/*.md` (pymupdf4llm, VLM-fallback через MainW)

## Быстрый старт

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # OMLX_BASE_URL, OBSIDIAN_*, SECOND_BRAIN_VAULT_ROOT

python scripts/second_brainctl.py status
python scripts/second_brainctl.py incoming-convert
python scripts/second_brainctl.py curate-raw --max-files 10 --max-items 3
python scripts/second_brainctl.py orchestrate-hybrid --once
```

Документация: [docs/getting-started.md](docs/getting-started.md) · [docs/architecture.md](docs/architecture.md) · [docs/configuration.md](docs/configuration.md) · [docs/paths.md](docs/paths.md) · [docs/obsidian.md](docs/obsidian.md) · [docs/installation.md](docs/installation.md)

## Структура репозитория

```
second_brain/          # Python-пакет (источник правды также в BibLLMsteak)
scripts/second_brainctl.py
requirements.txt
docs/
```

Путь встраивания в BibLLMsteak: `local-llm-agent/second_brain` + `local-llm-agent/scripts/second_brainctl.py`.

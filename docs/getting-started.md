# Быстрый старт

Полная установка: **[installation.md](installation.md)**. Пути: **[paths.md](paths.md)**.

## Требования

- Python 3.11+
- [Ollama](https://ollama.com/) + модель чата
- [Obsidian](https://obsidian.md/) — vault `{VAULT_ROOT}`
- Community plugin `smart-connections` в этом vault
- Настроенные пути: `config/paths.local.yaml` или `.env`

## Чистый vault (откат)

```powershell
.\scripts\reset_vault_hard.ps1 -Force
python main.py --agent rag --mode index --reindex
```

См. [obsidian.md](obsidian.md).

## Установка

```powershell
cd {REPO_ROOT}
copy config\paths.example.yaml config\paths.local.yaml
# edit vault_root and scan_roots
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

## RAG

```powershell
python main.py --agent rag --mode index --reindex
```

## Проверка

```powershell
python smoke_validate.py --skip-rag
python main.py --agent pipeline --mode run
```

## Команды

| Задача | Команда |
|--------|---------|
| PDF/DOCX | `python main.py --agent secondbrain --mode prepare` |
| raw → wiki | `python main.py --agent secondbrain --mode ingest` |
| Скан `{SCAN_ROOTS}` | `python main.py --agent system --mode scan` |
| Один файл | `python scripts/ingest_raw_file.py --file "{VAULT_ROOT}/raw/report.md"` |
| Ночной цикл | `python scripts/orchestrator_loop.py --hours 5 --interval-min 20` |
| Поиск RAG | `python main.py --agent rag --mode query --query "..."` |

## RAG в промптах агентов

Все LLM-агенты подмешивают релевантные чанки из Smart Connections индекса `{VAULT_ROOT}/.smart-env/multi` (`shared/rag_context.py`), чтобы не переполнять контекст модели.

## Groq

```env
LLM_PROVIDER=groq
GROQ_API_KEY=...
GROQ_MODEL=openai/gpt-oss-120b
```

Семантический индекс формирует Smart Connections (Obsidian).

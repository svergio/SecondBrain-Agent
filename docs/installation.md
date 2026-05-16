# Установка Second Brain (Obsidian + агенты)

Схема для любой ОС: **код в `{REPO_ROOT}`**, **данные vault в `{VAULT_ROOT}`**.

## 1. Роли каталогов

| Плейсхолдер | Типичное содержимое |
|-------------|---------------------|
| `{REPO_ROOT}` | Этот репозиторий (Python, агенты, `rules/`) |
| `{VAULT_ROOT}` | Obsidian vault: `raw/`, `wiki/`, `Research/`, `MOCs/`, `.smart-env/` |
| `{SCAN_ROOTS}` | Диски/папки для System agent (ваши проекты, данные) |

Пример mapping (у каждого клона свои пути — задаются в `paths.local.yaml` или `.env`):

```text
{REPO_ROOT}  ->  каталог с этим проектом
{VAULT_ROOT} ->  корень Obsidian vault
{SCAN_ROOTS} ->  каталоги для System scan
```

## 2. Настройка путей

```powershell
cd {REPO_ROOT}
copy config\paths.example.yaml config\paths.local.yaml
```

Отредактируйте `config/paths.local.yaml`:

```yaml
vault_root: /path/to/your/vault
scan_roots:
  - /path/to/scan-root-a
  - /path/to/scan-root-b
```

Альтернатива — `.env` (см. `.env.example`):

```env
SECOND_BRAIN_VAULT_ROOT=/path/to/your/vault
SECOND_BRAIN_SCAN_ROOTS=/path/a,/path/b
SECOND_BRAIN_LOG_DIR=/path/to/agent-logs
```

Подробнее: [paths.md](paths.md).

## 3. Структура vault

Создайте под `{VAULT_ROOT}`:

```text
{VAULT_ROOT}/
  raw/
  raw/incoming/
  raw/processed/
  raw/system-scan/
  wiki/
  Research/
  MOCs/
  Projects/
  .smart-env/       # создаётся Smart Connections
  .smart-env/multi/ # embeddings создаются Smart Connections
```

## 4. Obsidian

1. Установите [Obsidian](https://obsidian.md/).
2. **Open folder as vault** → `{VAULT_ROOT}`.
3. Включите community-плагин **Smart Connections** (`smart-connections`).
4. Агенты пишут markdown на диск; Smart Connections индексирует vault в `.smart-env/multi`.

Подробно: **[obsidian.md](obsidian.md)** — плагины (опционально), связь с RAG и агентами.

### Откат vault (чистый setup)

```powershell
cd {REPO_ROOT}
.\scripts\reset_vault_hard.ps1 -WhatIf
.\scripts\reset_vault_hard.ps1 -Force
```

С `-ClearAgentLogs` также очищается `{LOG_DIR}` (`SECOND_BRAIN_LOG_DIR`). Перед `-Force` лучше закрыть Obsidian (блокировки `.smart-env`). Полное поведение: **[obsidian.md](obsidian.md)**.

## 5. Python

```powershell
cd {REPO_ROOT}
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Заполните `.env` (ключи LLM + при необходимости пути).

## 6. Ollama

1. [Ollama](https://ollama.com/).
2. Каталог моделей — любой диск, через `OLLAMA_MODELS` (опционально).
3. Минимум:

```powershell
ollama pull deepseek-r1:14b
ollama pull qwen2.5vl:7b
```

## 7. RAG-индекс

```powershell
python main.py --agent rag --mode index --reindex
```

Индекс Smart Connections: `{VAULT_ROOT}/.smart-env/multi/`.

## 8. Docker / ai-local (опционально)

Если рядом используете отдельный compose-стек:

- **код** — в своём `{REPO_ROOT}` (например `ai-local`);
- **тома Docker, кэши, модели** — на диске с местом (задаётся в `.env` того проекта, не в этом репо).

SecondBrain-Agent для базового режима Docker **не требует**.

## 9. Первый прогон

```powershell
python smoke_validate.py --skip-rag
python main.py --agent rag --mode index
python main.py --agent secondbrain --mode ingest
python main.py --agent pipeline --mode run
```

## 10. Проверка конфигурации

```powershell
python -c "from shared.workspace import vault_root, scan_roots, repo_root; print(repo_root()); print(vault_root()); print(scan_roots())"
```

Должны отобразиться **ваши** пути, а не пути из чужой машины.

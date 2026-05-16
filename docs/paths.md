# Пути и диски

Все пути задаются локально (`paths.local.yaml` или `.env`).

## Плейсхолдеры в документации

| Плейсхолдер | Смысл |
|-------------|--------|
| `{REPO_ROOT}` | Корень клона SecondBrain-Agent |
| `{VAULT_ROOT}` | Корень Obsidian vault (Second Brain) |
| `{VAULT_ROOT}/raw` | Входящее сырьё |
| `{VAULT_ROOT}/wiki` | Структурированные заметки |
| `{VAULT_ROOT}/.smart-env/multi` | Индекс Smart Connections для RAG |
| `{SCAN_ROOTS}` | Список каталогов/дисков для System scan |
| `{LOG_DIR}` | Каталог логов агентов (по умолчанию `{REPO_ROOT}/logs`) |

## Как задать пути (выберите один способ)

### 1. Файл `config/paths.local.yaml` (рекомендуется)

```powershell
copy config\paths.example.yaml config\paths.local.yaml
```

```yaml
vault_root: /path/to/your/vault
log_dir: /path/to/agent-logs
scan_roots:
  - /path/to/scan-root-a
```

Файл в `.gitignore`, не коммитится.

### 2. Переменные окружения (`.env`)

```env
SECOND_BRAIN_VAULT_ROOT=/path/to/your/vault
SECOND_BRAIN_SCAN_ROOTS=/path/a,/path/b
```

Имеют приоритет над `paths.local.yaml` для vault, scan roots и log dir.

```env
SECOND_BRAIN_LOG_DIR=/path/to/agent-logs
```

### 3. Переопределения в yaml агентов

В `agents/*/config.yaml` можно явно указать, например, `raw_dir` или `scan_roots` — только если нужен нестандартный layout. По умолчанию пути **не дублируются** в yaml; берутся из `shared/workspace.py`.

## Логи агентов

`agent.log`, `run-state.json`, heartbeat orchestrator, аудит Cleaner — в `{LOG_DIR}`.

Задаётся `log_dir` в `paths.local.yaml` или `SECOND_BRAIN_LOG_DIR` в `.env`. Иначе `{REPO_ROOT}/logs/` (в репозитории только `logs/.gitkeep`).

## Приоритет

1. Явный ключ в yaml агента (если есть)
2. `SECOND_BRAIN_*` в `.env`
3. `config/paths.local.yaml`
4. Fallback: vault `{REPO_ROOT}/../SecondBrain`, логи `{REPO_ROOT}/logs`

## Правила агентов

`rules_path` по умолчанию: `{REPO_ROOT}/rules/AGENT_RULES_*.md` (не настраивается на другой диск без override).

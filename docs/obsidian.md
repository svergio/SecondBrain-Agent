# Obsidian и агенты

Smart Connections теперь является **основным RAG** для SecondBrain-Agent.

```mermaid
flowchart LR
  subgraph repo["{REPO_ROOT}"]
    AGENTS[SecondBrain_Agents]
    RAGSYNC[smart_connections_sync]
  end
  subgraph vault["{VAULT_ROOT}"]
    RAW[raw/]
    WIKI[wiki/]
    SMARTENV[".smart-env/multi/*.ajson"]
  end
  OBS[Obsidian_plus_SmartConnections]
  AGENTS --> RAW
  AGENTS --> WIKI
  OBS --> SMARTENV
  RAGSYNC --> SMARTENV
  AGENTS --> RAGSYNC
```

| Компонент | Кто управляет | Назначение |
|-----------|---------------|------------|
| `raw/`, `wiki/`, `Research/`, … | Агенты | Ingest, System scan, Wiki Engineer, Jury/Cleaner |
| `.smart-env/multi/*.ajson` | Smart Connections | Векторы семантического поиска |
| `.obsidian/` | Obsidian | Настройки vault и плагины |
| Wikilinks `[[note]]` | Агенты в markdown | Граф связей; Jury/Cleaner анализируют ссылки |

Агенты не вызывают UI Obsidian напрямую. Они читают тот же индекс Smart Connections, который обновляется плагином в открытом Obsidian.

## Плагины

### Обязательные

| Плагин | ID (Community) | Зачем |
|--------|----------------|--------|
| **Smart Connections** | `smart-connections` | Семантический индекс в `.smart-env`, который использует RAG пайплайн |

Установка:

1. Obsidian → **Settings** → **Community plugins** → Turn on community plugins.
2. **Browse** → `smart-connections` → **Install** → **Enable**.
3. Оставить Obsidian открытым во время `pipeline`/`orchestrator_loop`, чтобы плагин успевал переиндексировать изменения.

### Рекомендуемые (опционально, для UI)

| Плагин | ID (Community) | Зачем |
|--------|----------------|--------|
| **Dataview** | `dataview` | Запросы по `tags`/frontmatter |
| **Omnisearch** | `omnisearch` | Полнотекстовый поиск для ручной навигации |

### Не обязательны для пайплайна

| Плагин | Почему |
|--------|--------|
| Obsidian Git | Версионирование vault отдельно от агентов |
| Templater | Агенты генерируют заметки по `rules/` |

## Подключение к агенту

Связка строится через общий vault и Smart Connections index:

- `SECOND_BRAIN_VAULT_ROOT` указывает на vault, где установлен Smart Connections.
- `python main.py --agent rag --mode index --reindex` проверяет, что `.smart-env` готов и индекс обновляется.
- В `pipeline` стадия `smart_connections_sync` ожидает обновление индекса после записи новых заметок.

## Откат vault при setup

```powershell
cd {REPO_ROOT}
.\scripts\reset_vault_hard.ps1 -WhatIf
.\scripts\reset_vault_hard.ps1 -Force
.\scripts\reset_vault_hard.ps1 -Force -ClearAgentLogs
# удалить и Obsidian Bases (*.base) в корне vault:
# .\scripts\reset_vault_hard.ps1 -Force -PurgeBases
```

Скрипт:

- чистит `raw/`, `wiki/`, `Research/`, `MOCs/`, `Projects/`, `rag/` (в т.ч. старый `rag/chroma`, если был);
- чистит при наличии: `agent-logs/`, `logs/` в vault, `.trash`;
- **полностью удаляет `.smart-env`** (multi, event_logs, `smart_env.json`) и создаёт пустую папку — Smart Connections пересоберёт индекс в Obsidian;
- удаляет «висячие» в корне vault: `*.md`, `*.canvas`, `*.mdc` (`*.base` остаются, пока не указать `-PurgeBases`);
- по умолчанию удаляет `.obsidian/workspace.json` и `workspace-mobile.json` (сброс открытых вкладок); `-PreserveWorkspace` оставляет их;
- **закройте Obsidian** перед `-Force`, иначе Windows может держать блокировку на `.smart-env` / workspace;
- почти не трогает остальной `.obsidian/` (плагины, тема).

После hard reset:

```powershell
python main.py --agent rag --mode index --reindex
python main.py --agent pipeline --mode run
```

# Пути хранилища

Предполагается, что `SECOND_BRAIN_VAULT_ROOT` указывает на корень Obsidian vault.

| Путь | Роль |
|---|---|
| `Raw/` | Входящие markdown-экспорты и сконвертированные документы |
| `Raw/incoming/` | Drop-зона для `.pdf` / `.docx` |
| `Raw/incoming/_processed/` | Исходники после успешного `incoming-convert` |
| `Raw/.incoming_pdf_images/` | Опциональный дамп картинок страниц PDF |
| `Raw/_machine/` | Состояние пайплайнов, логи, distilled, VLM inbox, hybrid-сессии |
| `Raw/_machine/distilled/` | Knowledge cards после chat-distill |
| `Raw/_machine/vlm-inbox/` | Черновики VLM на файловой системе |
| `Raw/_machine/log/current/` | Текущие jsonl-трейсы (hybrid planner/research и т.п.) |
| `Wiki/` | Общий wiki-корпус |
| `Wiki/_machine/` | PID-локи wiki, метрики записи |
| `{Family}/` | Курируемые семейные заметки (напр. `Homelab/`, `Work-Dev/`) |
| `{Family}/_HOME.md` | Хаб семейства |
| `Promotion/` | Явная цель promote (никогда не `Важно/`) |
| `Экспорты чатов/` | Архив экспортов чатов (источник правды для дампов) |

Агенты пишут тела заметок через Obsidian REST, когда это возможно. Machine JSON, локи и сессии остаются на ФС под `_machine`.

Индекс `vault_rag` покрывает семейства + Wiki + distilled Raw; путь SQLite задаётся `VAULT_RAG_DB`.

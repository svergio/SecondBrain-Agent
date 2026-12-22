# Пути vault

`SECOND_BRAIN_VAULT` указывает на корень Obsidian vault. Список **тематических разделов** и защищённых папок задаётся в `config/second_brain.yaml` (`vault.families`, `vault.protected_folders`).

| Путь | Назначение |
|---|---|
| `Raw/` | Входящий markdown (экспорты чатов, конвертированные документы) |
| `Raw/incoming/` | Drop-зона для `.pdf` / `.docx` и аудио (`.ogg` / `.mp3` / `.wav` / …) |
| `Raw/incoming/_processed/` | Исходники после успешного convert / audio-ingest |
| `Raw/inbox/` | Inbox markdown (STT / VLM / внешний inbox) |
| `Raw/.incoming_pdf_images/` | Опциональный дамп картинок страниц PDF |
| `Raw/_machine/` | Состояние пайплайнов, логи, distilled, VLM inbox, сессии |
| `Raw/_machine/distilled/` | Карточки после chat-distill |
| `Raw/_machine/vlm-inbox/` | Черновики VLM (на ФС) |
| `Wiki/` | Общий wiki-корпус |
| `Wiki/_machine/` | PID-локи wiki, метрики записи |
| `{Section}/` | Курируемые заметки тематического раздела (имена из `vault.families`) |
| `{Section}/_HOME.md` | Хаб раздела (MOC) |
| `Promotion/` | Явный promote durable-заметок |
| Защищённые папки | См. `vault.protected_folders` — агенты туда не пишут |

При `vault.obsidian.rest: true` тела заметок сначала пишутся через Obsidian REST, при ошибке на ФС. При `false` запись сразу на ФС. Machine JSON и локи всегда на ФС под `_machine`.

Индекс `vault_rag` покрывает тематические разделы + Wiki + distilled Raw; путь SQLite задаётся `VAULT_RAG_DB` (или дефолт рядом с данными агента). При `vault.rag.vec_index: faiss_ivf` рядом появляется `*.faiss` (IVF + e-means).

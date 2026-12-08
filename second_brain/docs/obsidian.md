# Конвенции Obsidian

## Семейства

Курируемые заметки живут в папках семейств. Список задаётся в `config/second_brain.yaml` → `vault.families` (например `Homelab`, `Work-Dev`, `Startups`, …). У каждого семейства должен быть `_HOME.md` как хаб: свежие ссылки, scope и точки входа для агентов (`hubs-update`).

## Форма заметки

- YAML frontmatter: `title`, `tags`, опционально `family`, `sources`, даты
- Obsidian Flavored Markdown: wikilinks `[[Note]]`, callouts, embeds
- Предпочтительно одна каноническая заметка на тему; `curate-raw` склеивает связанные Raw-чаты в группы

## Bases / Canvas

- Файлы `.base` — отфильтрованные таблицы по свойствам семейства (status, project, tags)
- Файлы `.canvas` — пространственные карты проектов; агенты могут ссылаться на пути, но не подменяют ручную раскладку canvas, если пайплайн явно не пишет их

## Безопасность

- Агенты отказываются писать в папки из `vault.protected_folders` (по умолчанию `Важно/`)
- Promote с высокой уверенностью идёт в `Promotion/` через явную очередь
- Удаление шума/smoke в Raw в `curate-raw` — намеренное; архивы под `Экспорты чатов/` сохраняются

## Local REST

Все интерактивные put/get/search заметок идут через плагин Obsidian Local REST API, чтобы приложение оставалось источником правды для UI-состояния vault. Настройка ключа и порта — [installation.md](installation.md) и [configuration.md](configuration.md).

## Связь с агентом

Vault grounding подмешивает `_HOME` и снимок структуры перед задачей. Поиск: `vault_rag` → `obsidian_get` / `_HOME` → `vault_grep`. Тяжёлый обход тулов роль `decision` может делегировать на роль `tools` (`harness.allow_delegate`).

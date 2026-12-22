# Конвенции Obsidian

## Тематические разделы

Курируемые заметки живут в **корневых тематических папках** vault (в духе Areas / Resources из PARA: постоянные зоны вроде `Homelab`, `Work-Dev`, `Startups`). Список задаётся в `config/second_brain.yaml` → `vault.families` (ключ конфигурации исторический; по смыслу это разделы, не «семьи»).

У каждого раздела желателен `_HOME.md` — хаб вроде MOC (Map of Content): свежие ссылки, scope и точки входа для агентов (`hubs-update`).

## Форма заметки

- YAML frontmatter: `title`, `tags`, опционально `family` (id раздела), `sources`, даты
- Obsidian Flavored Markdown: wikilinks `[[Note]]`, callouts, embeds
- Одна каноническая заметка на тему; `curate-raw` сливает связанные чаты из Raw в одну заметку раздела

## Bases / Canvas

- Файлы `.base` — отфильтрованные таблицы по свойствам раздела (status, project, tags)
- Файлы `.canvas` — пространственные карты проектов; агенты могут ссылаться на пути, но не подменяют ручную раскладку, пока пайплайн явно не пишет canvas

## Безопасность

- Агенты не пишут в личные защищённые папки из `vault.protected_folders` (часто `Важно/`)
- Высокая уверенность → `Promotion/` только через явный enqueue
- Удаление шума из Raw в `curate-raw` намеренное; архивы чатов (если есть) остаются на месте

## Local REST

По умолчанию put/get/search заметок идут по файлам vault. Плагин Obsidian Local REST API нужен только при `vault.obsidian.rest: true`, чтобы открытый Obsidian оставался источником истины для UI vault.
